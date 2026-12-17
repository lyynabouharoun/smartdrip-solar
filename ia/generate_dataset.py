"""
SmartDrip-Solar - Préparation du jeu de données (partie IA, Mbr 2)
===================================================================

Ce script ne « fabrique » pas de fausses données : il télécharge un jeu de
données PUBLIC de vraies mesures, puis le met au format de notre projet.

Source : EcoIrrigate (Mendeley Data, DOI 10.17632/8x4v7yy3ds.1, licence CC BY 4.0)
  - 21 312 mesures réelles, une toutes les 15 minutes (5 janvier -> 25 avril 2025)
  - 2 fermes près de Kolkata (Inde), capteurs capacitifs sur nœuds solaires
  - copie du fichier CSV sur GitHub : spyder0010/EcoIrrigate

Ce que fait le script :
  1. Télécharge le CSV (ou lit une copie locale).
  2. Garde les colonnes qui correspondent à NOS capteurs et les renomme comme
     dans le JSON de l'ESP32 (soil_moisture, soil_temp_c, air_temp_c).
  3. Crée les entrées du modèle (features) et la cible :
        cible = humidité du sol dans 6 heures (soil_moisture_6h).
  4. Coupe les données DANS L'ORDRE DU TEMPS : 70 % train, 15 % val, 15 % test,
     en laissant un « trou » de 6 h entre les parties pour éviter toute fuite.
  5. Enregistre ia/data/dataset.csv (+ un petit résumé dans ia/data/dataset_info.json).

Lancement :  python ia/generate_dataset.py
"""

import json
from pathlib import Path

import numpy as np
import pandas as pd

# ---------------------------------------------------------------------------
# Paramètres (on peut les changer ici)
# ---------------------------------------------------------------------------
SOURCE_URL = (
    "https://raw.githubusercontent.com/spyder0010/EcoIrrigate/main/"
    "New_Dataset/kolkata_unified_dataset.csv"
)
HORIZON_H = 6                 # on prédit l'humidité du sol dans 6 heures
STEP_MIN = 15                 # une mesure toutes les 15 minutes dans EcoIrrigate
HORIZON_STEPS = HORIZON_H * 60 // STEP_MIN   # 6 h = 24 pas de 15 min
DELTA_STEPS = 60 // STEP_MIN                 # 1 h  = 4 pas de 15 min
TRAIN_FRAC, VAL_FRAC = 0.70, 0.15            # le reste (15 %) = test

HERE = Path(__file__).resolve().parent
OUT_DIR = HERE / "data"
LOCAL_COPY = OUT_DIR / "ecoirrigate_raw.csv"

# Les entrées du modèle, dans CET ORDRE (le Fog et l'ESP32 doivent utiliser le même)
FEATURES = [
    "soil_moisture",           # humidité du sol maintenant (0 à 1, comme dans le JSON)
    "soil_moisture_delta_1h",  # variation de l'humidité sur la dernière heure
    "soil_moisture_delta_3h",  # variation sur les 3 dernières heures
    "soil_moisture_delta_6h",  # variation sur les 6 dernières heures
    "soil_moisture_std_3h",    # agitation de l'humidité sur 3 h (écart-type)
    "soil_temp_c",             # température du sol (°C)
    "air_temp_c",              # température de l'air (°C)
    "air_temp_delta_1h",       # variation de la température de l'air sur 1 h
    "hour_sin",                # heure de la journée, codée en cercle (sinus)
    "hour_cos",                # heure de la journée, codée en cercle (cosinus)
]
TARGET = "soil_moisture_6h"


def load_raw() -> pd.DataFrame:
    """Lit la copie locale si elle existe, sinon télécharge le CSV public."""
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    if LOCAL_COPY.exists():
        print(f"[DATA] Lecture de la copie locale : {LOCAL_COPY}")
        return pd.read_csv(LOCAL_COPY, parse_dates=["Timestamp"])
    print(f"[DATA] Téléchargement : {SOURCE_URL}")
    raw = pd.read_csv(SOURCE_URL, parse_dates=["Timestamp"])
    raw.to_csv(LOCAL_COPY, index=False)
    return raw


def build_features(raw: pd.DataFrame) -> pd.DataFrame:
    """Renomme les colonnes comme dans notre JSON et calcule features + cible."""
    df = pd.DataFrame({
        "ts": raw["Timestamp"],
        "farm": raw["Farm_ID"],
        # EcoIrrigate donne l'humidité en % (ex. 14.15) -> on passe en 0..1 (0.1415)
        "soil_moisture": raw["Volumetric_Moisture_Pct"] / 100.0,
        "soil_temp_c": raw["Soil_Temperature_C"],
        "air_temp_c": raw["Atm_Temperature_C"],
    })
    df = df.sort_values(["farm", "ts"]).reset_index(drop=True)

    hour = df["ts"].dt.hour + df["ts"].dt.minute / 60.0
    df["hour_sin"] = np.sin(2 * np.pi * hour / 24)
    df["hour_cos"] = np.cos(2 * np.pi * hour / 24)

    # Calculs « dans le temps » faits ferme par ferme (on ne mélange pas les 2 fermes)
    g = df.groupby("farm")["soil_moisture"]
    # Variables tirées du PASSÉ uniquement (l'ESP32 peut les calculer avec un petit historique)
    df["soil_moisture_delta_1h"] = df["soil_moisture"] - g.shift(DELTA_STEPS)
    df["soil_moisture_delta_3h"] = df["soil_moisture"] - g.shift(3 * DELTA_STEPS)
    df["soil_moisture_delta_6h"] = df["soil_moisture"] - g.shift(6 * DELTA_STEPS)
    df["soil_moisture_std_3h"] = g.transform(lambda s: s.rolling(3 * DELTA_STEPS).std())
    df["air_temp_delta_1h"] = df["air_temp_c"] - df.groupby("farm")["air_temp_c"].shift(DELTA_STEPS)
    # La cible regarde dans le FUTUR
    df[TARGET] = g.shift(-HORIZON_STEPS)

    # Les premières lignes (pas de passé) et les dernières (pas de futur) sont retirées
    return df.dropna(subset=FEATURES + [TARGET]).reset_index(drop=True)


def chronological_split(df: pd.DataFrame) -> pd.DataFrame:
    """Coupe train / val / test selon le temps, avec un trou de 6 h entre les parties.

    Pourquoi un trou ? La cible d'une ligne de train regarde 6 h dans le futur.
    Sans trou, la cible des dernières lignes de train serait une mesure de val :
    ce serait une petite fuite de données.
    """
    times = np.sort(df["ts"].unique())
    t_val = times[int(len(times) * TRAIN_FRAC)]
    t_test = times[int(len(times) * (TRAIN_FRAC + VAL_FRAC))]
    gap = pd.Timedelta(hours=HORIZON_H)

    df["split"] = "test"
    df.loc[df["ts"] < t_test, "split"] = "val"
    df.loc[df["ts"] < t_val, "split"] = "train"
    in_gap = ((df["ts"] >= t_val - gap) & (df["ts"] < t_val)) | \
             ((df["ts"] >= t_test - gap) & (df["ts"] < t_test))
    return df[~in_gap].reset_index(drop=True)


def main():
    raw = load_raw()
    print(f"[DATA] Brut : {len(raw)} lignes, {raw['Farm_ID'].nunique()} fermes")

    df = chronological_split(build_features(raw))
    out = OUT_DIR / "dataset.csv"
    df.to_csv(out, index=False)

    info = {
        "source": "EcoIrrigate, Mendeley Data, DOI 10.17632/8x4v7yy3ds.1 (CC BY 4.0)",
        "pas_de_temps_min": STEP_MIN,
        "horizon_h": HORIZON_H,
        "features": FEATURES,
        "target": TARGET,
        "lignes": {s: int((df["split"] == s).sum()) for s in ["train", "val", "test"]},
        "periodes": {
            s: [str(df.loc[df["split"] == s, "ts"].min()),
                str(df.loc[df["split"] == s, "ts"].max())]
            for s in ["train", "val", "test"]
        },
    }
    (OUT_DIR / "dataset_info.json").write_text(json.dumps(info, indent=2, ensure_ascii=False))

    print(f"[DATA] Jeu final : {len(df)} lignes -> {out}")
    for s in ["train", "val", "test"]:
        print(f"   {s:5s} : {info['lignes'][s]:6d} lignes  "
              f"({info['periodes'][s][0][:10]} -> {info['periodes'][s][1][:10]})")


if __name__ == "__main__":
    main()
