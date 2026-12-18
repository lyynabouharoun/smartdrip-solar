# Logique de décision énergétique (J3, Mbr 1)

Modules : `docker/fog/decision.py` (règles, indépendant du modèle IA et de MQTT) et `docker/fog/predictor.py` (entrées du modèle de Mbr 2 et prédiction à H+6), appelés par `fog_service.py`.

## Entrées

| Entrée | Source | Unité |
|---|---|---|
| `soil_now` | `sensors/soil` → `soil_moisture` | 0 à 1 |
| `soil_pred` | modèle de Mbr 2 (`model_fog.joblib`), humidité à H+6 | 0 à 1 (None si modèle absent) |
| `pv_w` | `sensors/energy` → `pv_w` | W |
| `soc` | `sensors/energy` → `soc`, sinon estimé depuis `batt_v` (batterie 12 V) | % |
| `hour` | horloge du Fog (heure locale) | 0 à 23 |
| `pump_on` | `pump/state` | booléen |
| `cooldown_remaining_s` | Fog (120 s partagé avec l'API) | s |
| `rain_expected` | prévision météo (optionnelle, False par défaut) | booléen |

## Sortie

`action` (`pump_on`, `pump_off`, `none`) + `duration_s` + `rule` + `reason` (texte pour les journaux et la base).

## Règles (évaluées dans l'ordre, la première qui s'applique décide)

| Règle | Condition | Décision |
|---|---|---|
| R0 | Entrées hors plage | Aucune action |
| R1 | SoC < 20 % | Arrêt forcé (pump_off si en marche), irrigation interdite |
| R2 | Pompe en marche | pump_off si humidité ≥ 0,70, sinon rien (le timer ESP32 coupe) |
| R3 | Humidité actuelle ET prédite ≥ 0,30 | Aucune action (pas de besoin) |
| R4 | Cooldown actif | Aucune action |
| R5 | Pluie prévue et sol non critique (≥ 0,15) | Report |
| R6 | Besoin ET (PV ≥ 10 W OU SoC ≥ 50 %) | pump_on, durée selon le déficit |
| R7 | Besoin, énergie basse, humidité < 0,15 | pump_on d'urgence, durée divisée par 2 |
| R8 | Besoin, énergie basse, avant 17 h | Report aux heures ensoleillées |
| R9 | Besoin, énergie basse, après 17 h | Report au lendemain matin |

« Besoin » = humidité actuelle < 0,30 OU humidité prédite à H+6 < 0,30 : grâce au modèle, le Fog arrose avant que le sol ne devienne sec.

## Durée d'arrosage

`durée = (0,55 − min(actuelle, prédite)) × 100 × 2 s`, bornée entre 10 s et 60 s. Exemple : humidité 0,40 et prédiction 0,30 → déficit 25 points → 50 s.
Le firmware garde sa propre limite (`MAX_RUN_S`) et le cooldown de 120 s empêche les démarrages répétés.

## Estimation du SoC

L'ESP32 n'envoie que `batt_v`. Le SoC est estimé par interpolation sur la courbe tension/charge d'une batterie 12 V plomb-acide au repos (12,10 V ≈ 50 %, 11,66 V ≈ 20 %, 12,73 V = 100 %). C'est une approximation : sous charge la tension baisse, une mesure de courant (INA219) donnera une meilleure estimation.

## Paramètres (en tête de `decision.py`)

Seuils 0,30 / 0,70 / 0,55 / 0,15, SoC 20 % / 50 %, PV 10 W (pompe simulée 12 V × 0,7 A = 8,4 W), 2 s par point, 10 à 60 s, journée 7 h à 17 h. Ce sont des valeurs de simulation à recalibrer sur le matériel.

## Tests unitaires de decision.py (23 tests)

| Scénario | Décision attendue | Règle |
|---|---|---|
| Sol sec + batterie pleine | pump_on | R6 |
| Sol sec + batterie faible + nuageux, matin | report | R8 |
| Sol sec + batterie faible + plein soleil | pump_on | R6 |
| Nuit + batterie faible | report au matin | R9 |
| Nuit + batterie pleine | pump_on | R6 |
| Pluie prévue | report | R5 |
| Pluie prévue mais sol critique | pump_on | R7/R6 |
| SoC critique, pompe en marche | pump_off | R1 |
| SoC critique, sol très sec | aucune action | R1 |
| Sol critique + batterie basse | pump_on réduit | R7 |
| Sol correct mais sec prévu à H+6 | pump_on (anticipation) | R6 |
| Sans modèle IA | décision sur l'humidité actuelle | R3/R6 |
| Pompe en marche + sol humide | pump_off | R2 |
| Cooldown actif | aucune action | R4 |
| Entrées invalides (5 cas) | aucune action | R0 |
| Durée bornée et proportionnelle, SoC depuis la tension | valeurs attendues | |

## Intégration dans le Fog

Chaîne : `sensors/soil` + `sensors/air` → historique par zone → `predictor.py` (10 entrées, modèle `ia/models/model_fog.joblib`, humidité à H+6) → `sensors/energy` (pv_w, batt_v → SoC) → `decide()` → `pump/cmd` (QoS 1, non retenu, `max_s` = durée calculée, `source` = `ia`).

Chaque décision est publiée (retenue) sur `smartdrip/<zone>/decision` : entrées, prédiction, action, durée, règle, raison, temps de calcul. La base de Mbr 4 et le tableau de bord peuvent s'y abonner.

Si le modèle est absent, le Fog décide sur l'humidité actuelle (pas de panne).

Variables (docker-compose / `.env`) : `TIME_SCALE` (60 = 1 h d'historique en 1 min pour la démo), `SIM_HOUR` (forcer l'heure, ex. 22 pour la nuit), `RAIN_EXPECTED` (1 = pluie prévue), `UTC_OFFSET_H` (1 pour l'Algérie).

## Résultats des tests

- 33 tests pytest : 23 sur les règles, 5 sur les entrées du modèle et le vrai modèle de Mbr 2, 5 sur la chaîne Fog avec des messages MQTT simulés.
- Test de bout en bout (Docker : broker TLS + Fog + API, simulateur `simulation/energy_scenarios.py`) : sol sec + batterie pleine → pump_on 60 s (R6), la commande arrive au nœud simulé ; SoC 10 % → irrigation interdite (R1) ; le cooldown de 120 s bloque les démarrages suivants (R4) ; temps de décision environ 0,01 ms.
