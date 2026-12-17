# Partie IA de SmartDrip-Solar (Mbr 2)

Le modèle prédit **l'humidité du sol dans 6 heures**, à partir des mesures actuelles et de leur évolution récente.

## Lancer

```bash
pip install -r ia/requirements.txt matplotlib
python ia/generate_dataset.py   # télécharge EcoIrrigate et prépare ia/data/dataset.csv
python ia/train_baseline.py     # entraîne, compare et exporte les modèles
```

## Données

EcoIrrigate (Mendeley Data, DOI 10.17632/8x4v7yy3ds.1, licence CC BY 4.0) : 21 312 mesures réelles
prises toutes les 15 minutes, du 5 janvier au 25 avril 2025, sur 2 fermes équipées de nœuds solaires.
Le découpage est chronologique : 70 % pour train, 15 % pour val et 15 % pour test, avec un trou de 6 h
entre les parties pour éviter toute fuite de données.

Limites : le jeu de données ne contient ni l'humidité de l'air (DHT22) ni l'état de la pompe.

## Fichiers produits

| Fichier | Pour qui | Rôle |
|---|---|---|
| `models/model_fog.joblib` | Mbr 1 (Fog) | `d = joblib.load(...)` ; `d["model"].predict([x])` donne la **variation** ; humidité à 6 h = `x[0] + variation` ; ordre des entrées dans `d["features"]` |
| `edge/model.h` | Mbr 5 (ESP32) | `smartdrip_predict(x)` donne directement l'humidité prévue à 6 h |
| `edge/test_data.h` | Mbr 5 (ESP32) | 200 exemples de test pour le contrôle PC = ESP32 |
| `reports/metrics.json`, `reports/*.png` | Rapport | métriques et figures |
