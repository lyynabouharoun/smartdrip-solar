# Cloud : scénario S1

Le modèle du Fog (`ia/models/model_fog.joblib`) exécuté sur un serveur distant, pour le comparer
au Fog (S2) et à l'ESP32 (S3).

| Fichier | Rôle |
|---|---|
| `app.py` | API : `POST /predict` (10 entrées -> humidité à H+6), `GET /health`, documentation sur `/docs` |
| `Dockerfile` | Image, à construire depuis la racine : `docker build -f cloud/Dockerfile -t smartdrip-cloud .` |
| `mesure_s1.py` | Mesures depuis le PC : latence et test de coupure (rien à installer) |
| `resultats/` | CSV et JSON produits par `mesure_s1.py` |

## Hébergement (Render, offre gratuite)

New > Web Service, dépôt GitHub, langage **Docker**, Dockerfile Path `cloud/Dockerfile`,
Root Directory vide, offre **Free**. Le service s'endort après 15 min sans requête ;
le script attend son réveil avant de mesurer.

## Mesures (depuis la racine du dépôt)

```
python cloud/mesure_s1.py https://MON-SERVICE.onrender.com
python cloud/mesure_s1.py https://MON-SERVICE.onrender.com --coupure
```

`total` = temps vu du PC, `inférence` = calcul du modèle sur le serveur, `réseau` = différence des deux
(transport, proxy de l'hébergeur, décodage JSON).
