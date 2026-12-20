# SmartDrip-Solar

Irrigation goutte-à-goutte solaire intelligente (M2 I2A, Université de Boumerdès).
Architecture Edge / Fog : un ESP32 (FreeRTOS, simulé dans Wokwi) mesure le sol, l'air
et l'énergie, un broker Mosquitto sécurisé (TLS 8883) relie l'ESP32 au Fog, et le Fog
décide de l'arrosage avec un modèle IA et l'énergie disponible.

| Dossier | Contenu |
|---|---|
| `firmware/` | Firmware ESP32 (PlatformIO + Wokwi) : capteurs, pompe, MQTT TLS, IA embarquée (tâche `T5_ia`) |
| `docker/mosquitto/` | Broker : `config/` (mosquitto.conf, acl), `certs/gen_certs.sh` |
| `docker/fog/` | Service Fog : décision énergétique (`decision.py`, règles R0-R9) + prédiction IA (`predictor.py`) |
| `docker/api/` | API REST FastAPI + stockage SQLite (`/latest`, `/history`, `/predictions`, `/decisions`, `/commands`, `/status`, `POST /pump`) |
| `docker/dashboard/` | Tableau de bord Streamlit (port 8501) |
| `ia/` | Jeu de données, entraînement, modèles (`models/model_fog.joblib`, `edge/model.h`), voir `ia/README.md` |
| `simulation/` | ESP32 simulé (`energy_scenarios.py`), abonné MQTT, envoi de commande, test TLS |

## Topics MQTT

`smartdrip/<zone>/sensors/{soil,air,energy}`, `pump/cmd` (QoS 1, non retenu),
`pump/state` (retenu), `event`, `status` (LWT online/offline), `decision` (Fog),
`edge/prediction` (ESP32). Comptes : `esp32`, `fog`, `api`, `dashboard` (droits dans `config/acl`).

## Installation (chaque machine)

Les secrets ne sont pas dans le dépôt : chaque machine crée les siens.
Les commandes ci-dessous se lancent dans `docker/` (PowerShell ; en cmd remplacer `${PWD}` par `%cd%`).

1. **Certificats TLS** (crée `ca.crt`, `ca.key`, `server.crt`, `server.key`) :
   ```
   docker run --rm -v "${PWD}/mosquitto/certs:/w" -w /w --entrypoint sh alpine/openssl gen_certs.sh
   ```
   Cela remplace aussi `ca.crt` : il faut ensuite le recopier dans `firmware/include/secrets.h`.
2. **Comptes MQTT** (fichier `mosquitto/config/passwd`) :
   ```
   docker run --rm -v "${PWD}/mosquitto/config:/c" eclipse-mosquitto:2 sh -c "touch /c/passwd && mosquitto_passwd -b /c/passwd esp32 MDP_ESP32 && mosquitto_passwd -b /c/passwd fog MDP_FOG && mosquitto_passwd -b /c/passwd api MDP_API && mosquitto_passwd -b /c/passwd dashboard MDP_DASH && chmod 644 /c/passwd"
   ```
3. **Variables** : copier `.env.example` en `.env` et mettre les mêmes mots de passe (fog, api) et une clé d'API.
4. **Lancer** :
   ```
   docker compose up -d --build
   docker compose logs -f fog
   ```
   API : http://localhost:8000/docs (en-tête `X-API-Key`), tableau de bord : http://localhost:8501.

## Firmware (Wokwi + PlatformIO)

1. Copier `firmware/include/secrets.h.example` en `firmware/include/secrets.h`, mettre le mot de passe
   `esp32` et coller le contenu de `docker/mosquitto/certs/ca.crt`.
2. Dans VS Code (extensions PlatformIO et Wokwi) : ouvrir `firmware/`, compiler, puis lancer la simulation.
   L'ESP32 se connecte à `host.wokwi.internal:8883` (le broker de la machine).

## Tests

```
pip install -r docker/fog/requirements.txt -r docker/api/requirements.txt pytest httpx
cd docker/fog && python -m pytest -q      # décision + prédicteur + service Fog
cd docker/api && python -m pytest -q      # API (sans broker)
```

Sans Wokwi, `simulation/energy_scenarios.py` joue un ESP32 (zone `sim`) :
```
set ESP32_MQTT_PASS=MDP_ESP32
python simulation/energy_scenarios.py --list
python simulation/energy_scenarios.py sec_batterie_pleine
```

## Problèmes fréquents

- **`Unable to load server key file` / `Permission denied` sur `server.key` ou `passwd`** : les fichiers
  ont été créés sans droits de lecture pour l'utilisateur `mosquitto` du conteneur. Relancer
  `gen_certs.sh` (il fait `chmod 644`) ou `chmod 644 mosquitto/certs/server.key mosquitto/config/passwd`.
  Après un clone, `server.key` n'existe pas : l'étape 1 est obligatoire.
- **L'ESP32 ne se connecte pas (TLS)** : le `ca.crt` collé dans `secrets.h` n'est pas celui du broker
  (certificats régénérés). Recopier le `ca.crt` actuel.
- **Horloge de l'ESP32 décalée** (Wokwi) : le Fog et l'API écrivent `valid_until` dans l'horloge de
  l'ESP32 (à partir du `ts` reçu), donc les commandes ne sont pas refusées comme expirées.
  `GET /status` affiche le décalage mesuré (`esp32_clock_offset_s`).
- **Mosquitto sous Windows sans Docker** : `docker/mosquitto/config/mosquitto-windows.conf`
  (chemins à adapter au dossier du dépôt).
