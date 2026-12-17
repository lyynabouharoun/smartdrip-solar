"""
SmartDrip-Solar - Entraînement et comparaison des modèles (partie IA, Mbr 2)
===========================================================================

À lancer APRÈS generate_dataset.py :   python ia/train_baseline.py

Question posée au modèle :
    « Vu les mesures de maintenant, quelle sera l'humidité du sol dans 6 heures ? »

Astuce utilisée : au lieu de prédire directement l'humidité future, les modèles
prédisent de COMBIEN elle va changer (le « delta »). Ensuite :
    humidité dans 6 h = humidité maintenant + delta prédit
C'est plus facile pour un Random Forest, qui ne sait pas sortir des valeurs
vues pendant l'entraînement.

Les 3 modèles comparés :
  1. Persistance      : « dans 6 h ce sera pareil qu'aujourd'hui » (delta = 0).
                        C'est le modèle le plus bête possible ; il faut faire mieux.
  2. Régression linéaire : la référence simple (baseline) demandée.
  3. Random Forest    : le modèle avancé, réglé sur le jeu de validation.
Puis un 4e : un PETIT Random Forest (compressé) pour l'ESP32, exporté en C.

Méthode (sans tricher avec le test) :
  a) on entraîne sur TRAIN et on choisit les réglages sur VAL ;
  b) on ré-entraîne le modèle choisi sur TRAIN + VAL (données plus récentes),
     comme le ferait le Cloud quand de nouvelles données arrivent ;
  c) on mesure UNE SEULE FOIS sur TEST.
On garde aussi le score test SANS ré-entraînement : la différence montre la
« dérive » des données (avril est plus humide et agité que janvier-mars).

Fichiers produits :
  ia/models/model_fog.joblib   -> pour le service Fog (Mbr 1)
  ia/edge/model.h              -> le petit modèle en C pour l'ESP32 (Mbr 5)
  ia/edge/test_data.h          -> 200 exemples de test + résultats attendus (contrôle PC = ESP32)
  ia/reports/metrics.json      -> toutes les métriques
  ia/reports/comparaison_modeles.png, ia/reports/predit_vs_reel.png -> figures pour le rapport
"""

import json
import time
from pathlib import Path

import joblib
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestRegressor
from sklearn.linear_model import LinearRegression
from sklearn.metrics import mean_absolute_error, mean_squared_error
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

HERE = Path(__file__).resolve().parent
DATA = HERE / "data" / "dataset.csv"
INFO = json.loads((HERE / "data" / "dataset_info.json").read_text())
FEATURES = INFO["features"]
TARGET = INFO["target"]
SEED = 42
N_EDGE_TEST = 200

for d in ["models", "edge", "reports"]:
    (HERE / d).mkdir(exist_ok=True)


# ---------------------------------------------------------------------------
# 1. Chargement et découpage (déjà fait par generate_dataset.py)
# ---------------------------------------------------------------------------
df = pd.read_csv(DATA, parse_dates=["ts"])
parts = {s: df[df["split"] == s] for s in ["train", "val", "test"]}
X = {s: p[FEATURES].to_numpy(dtype=np.float32) for s, p in parts.items()}
now = {s: p["soil_moisture"].to_numpy() for s, p in parts.items()}
y = {s: p[TARGET].to_numpy() for s, p in parts.items()}
delta = {s: y[s] - now[s] for s in y}          # ce que les modèles apprennent
# TRAIN + VAL réunis, pour le ré-entraînement final
X["trainval"] = np.vstack([X["train"], X["val"]])
delta["trainval"] = np.concatenate([delta["train"], delta["val"]])
print(f"[IA] train={len(y['train'])}  val={len(y['val'])}  test={len(y['test'])}")


def scores(y_true, y_pred):
    """MAE et RMSE en points d'humidité (%) pour que ce soit lisible."""
    return {
        "MAE_pts": round(100 * mean_absolute_error(y_true, y_pred), 3),
        "RMSE_pts": round(100 * np.sqrt(mean_squared_error(y_true, y_pred)), 3),
    }


def evaluate(model, name):
    """Scores val + test sans ré-entraînement, puis ré-entraînement sur train+val et test final."""
    res = {"val": scores(y["val"], now["val"] + model.predict(X["val"])),
           "test_sans_reentrainement": scores(y["test"], now["test"] + model.predict(X["test"]))}
    model.fit(X["trainval"], delta["trainval"])
    res["test"] = scores(y["test"], now["test"] + model.predict(X["test"]))
    results[name] = res
    return model


def infer_time_ms(model, Xs):
    """Temps moyen pour UNE prédiction (sur PC), en millisecondes."""
    t0 = time.perf_counter()
    for i in range(200):
        model.predict(Xs[i:i + 1])
    return round((time.perf_counter() - t0) / 200 * 1000, 3)


results = {}

# ---------------------------------------------------------------------------
# 2. Persistance (référence la plus simple)
# ---------------------------------------------------------------------------
results["Persistance"] = {s: scores(y[s], now[s]) for s in ["val", "test"]}

# ---------------------------------------------------------------------------
# 3. Régression linéaire (baseline)
# ---------------------------------------------------------------------------
lin = make_pipeline(StandardScaler(), LinearRegression())
lin.fit(X["train"], delta["train"])
lin = evaluate(lin, "Regression lineaire")

# ---------------------------------------------------------------------------
# 4. Random Forest : on essaie quelques réglages et on garde le meilleur SUR VAL
#    (le test n'est jamais utilisé pour choisir : sinon ce serait de la triche)
# ---------------------------------------------------------------------------
best_rf, best_mae = None, np.inf
for depth in [6, 10, 14]:
    for leaf in [5, 20, 50]:
        rf = RandomForestRegressor(n_estimators=100, max_depth=depth,
                                   min_samples_leaf=leaf, n_jobs=-1, random_state=SEED)
        rf.fit(X["train"], delta["train"])
        mae = mean_absolute_error(y["val"], now["val"] + rf.predict(X["val"]))
        print(f"   RF depth={depth:2d} leaf={leaf:2d} -> MAE val = {100 * mae:.3f} pts")
        if mae < best_mae:
            best_rf, best_mae = rf, mae
rf = evaluate(best_rf, "Random Forest")
results["Random Forest"]["reglages"] = {"n_estimators": 100,
                                       "max_depth": rf.max_depth,
                                       "min_samples_leaf": rf.min_samples_leaf}

# Le modèle du Fog = le meilleur des modèles appris (linéaire ou RF) sur VAL
fog_name = min(["Regression lineaire", "Random Forest"],
               key=lambda m: results[m]["val"]["MAE_pts"])
fog_model = lin if fog_name == "Regression lineaire" else rf
fog_path = HERE / "models" / "model_fog.joblib"
joblib.dump({"model": fog_model, "name": fog_name, "features": FEATURES,
             "predicts": "delta", "horizon_h": INFO["horizon_h"]}, fog_path)
results[fog_name]["taille_Ko"] = round(fog_path.stat().st_size / 1024, 1)
results[fog_name]["temps_inference_ms_PC"] = infer_time_ms(fog_model, X["test"])

# ---------------------------------------------------------------------------
# 5. Compression pour l'ESP32 : un PETIT Random Forest
#    (peu d'arbres, peu profonds) -> tient dans la mémoire du microcontrôleur
# ---------------------------------------------------------------------------
best_small, best_mae = None, np.inf
for n in [5, 10]:
    for depth in [4, 5, 6]:
        s = RandomForestRegressor(n_estimators=n, max_depth=depth, min_samples_leaf=20,
                                  random_state=SEED)
        s.fit(X["train"], delta["train"])
        mae = mean_absolute_error(y["val"], now["val"] + s.predict(X["val"]))
        if mae < best_mae:
            best_small, best_mae = s, mae
small = evaluate(best_small, "Petit RF (Edge)")
results["Petit RF (Edge)"]["reglages"] = {"n_estimators": small.n_estimators,
                                         "max_depth": small.max_depth}


# ---------------------------------------------------------------------------
# 6. Export du petit modèle en C (model.h), sans bibliothèque externe
#    Chaque arbre = une liste de nœuds. Pour un nœud :
#      si x[feature] <= seuil -> aller à gauche, sinon -> à droite
#      une feuille (feature = -1) contient la valeur prédite (le delta)
# ---------------------------------------------------------------------------
feat, thr, left, right, val, roots = [], [], [], [], [], []
for est in small.estimators_:
    t = est.tree_
    off = len(feat)
    roots.append(off)
    for i in range(t.node_count):
        leaf = t.children_left[i] == -1
        feat.append(-1 if leaf else int(t.feature[i]))
        # seuil arrondi au float32 juste en dessous : « x <= seuil » donne alors
        # exactement le même résultat en C (float) qu'en Python (double)
        th = np.float32(t.threshold[i])
        if th > t.threshold[i]:
            th = np.nextafter(th, np.float32(-np.inf))
        thr.append(0.0 if leaf else float(th))
        left.append(-1 if leaf else off + int(t.children_left[i]))
        right.append(-1 if leaf else off + int(t.children_right[i]))
        val.append(float(t.value[i][0][0]))


def c_float(v):
    txt = f"{np.float32(v):.9g}"
    if "." not in txt and "e" not in txt:
        txt += ".0"            # en C, « 0f » est invalide : il faut « 0.0f »
    return txt + "f"


def c_floats(a):
    return ", ".join(c_float(v) for v in a)


def c_ints(a):
    return ", ".join(str(v) for v in a)


n_nodes = len(feat)
header = f"""// SmartDrip-Solar - petit Random Forest pour l'ESP32 (généré par ia/train_baseline.py)
// Prédit l'humidité du sol dans {INFO['horizon_h']} h.
// Entrées (dans cet ordre) : {', '.join(FEATURES)}
// Utilisation : float h6 = smartdrip_predict(x);   // x = tableau de {len(FEATURES)} floats
// Calcul des entrées sur l'ESP32 : garder une mesure toutes les 15 min dans un historique
// de 25 valeurs (6 h). delta_Xh = valeur actuelle - valeur il y a X h ;
// std_3h = écart-type (formule avec n-1) des 12 dernières valeurs d'humidité ;
// hour_sin/cos = sin/cos(2*pi*heure_decimale/24).
#pragma once
#include <stdint.h>

#define SD_N_FEATURES {len(FEATURES)}
#define SD_N_TREES {len(roots)}
#define SD_N_NODES {n_nodes}

static const int16_t SD_FEATURE[SD_N_NODES] = {{{c_ints(feat)}}};
static const float   SD_THRESHOLD[SD_N_NODES] = {{{c_floats(thr)}}};
static const int16_t SD_LEFT[SD_N_NODES] = {{{c_ints(left)}}};
static const int16_t SD_RIGHT[SD_N_NODES] = {{{c_ints(right)}}};
static const float   SD_VALUE[SD_N_NODES] = {{{c_floats(val)}}};
static const int16_t SD_ROOT[SD_N_TREES] = {{{c_ints(roots)}}};

// Renvoie l'humidité du sol prévue dans {INFO['horizon_h']} h (entre 0 et 1)
static inline float smartdrip_predict(const float *x) {{
  float sum = 0.0f;
  for (int t = 0; t < SD_N_TREES; t++) {{
    int16_t n = SD_ROOT[t];
    while (SD_FEATURE[n] >= 0) {{
      n = (x[SD_FEATURE[n]] <= SD_THRESHOLD[n]) ? SD_LEFT[n] : SD_RIGHT[n];
    }}
    sum += SD_VALUE[n];
  }}
  return x[0] + sum / SD_N_TREES;   // humidité actuelle + variation prédite
}}
"""
(HERE / "edge" / "model.h").write_text(header)


def predict_like_c(x):
    """Même calcul que le code C, en float32, pour le contrôle PC = ESP32."""
    x = np.float32(x)
    s = np.float32(0)
    for r in roots:
        n = r
        while feat[n] >= 0:
            n = left[n] if x[feat[n]] <= np.float32(thr[n]) else right[n]
        s = np.float32(s + np.float32(val[n]))
    return np.float32(x[0] + s / np.float32(len(roots)))


# Vérification : notre calcul « façon C » = scikit-learn (à la précision float près)
pc_pred = np.array([predict_like_c(r) for r in X["test"]])
max_diff = float(np.max(np.abs(pc_pred - (now["test"] + small.predict(X["test"])))))

# 200 exemples de test répartis sur toute la période, pour le rejeu dans Wokwi
idx = np.linspace(0, len(X["test"]) - 1, N_EDGE_TEST).astype(int)
rows_x = ",\n  ".join("{" + c_floats(X["test"][i]) + "}" for i in idx)
test_h = f"""// SmartDrip-Solar - {N_EDGE_TEST} exemples du jeu de TEST pour le rejeu sur l'ESP32
// Pour chaque exemple : entrées, vraie valeur, et prédiction attendue (calculée sur PC).
// Contrôle : |smartdrip_predict(SD_X_TEST[i]) - SD_PRED_PC[i]| doit être < 1e-5
#pragma once
#define SD_N_TEST {N_EDGE_TEST}
static const float SD_X_TEST[SD_N_TEST][{len(FEATURES)}] = {{
  {rows_x}
}};
static const float SD_Y_TEST[SD_N_TEST] = {{{c_floats(y['test'][idx])}}};
static const float SD_PRED_PC[SD_N_TEST] = {{{c_floats(pc_pred[idx])}}};
"""
(HERE / "edge" / "test_data.h").write_text(test_h)

# Taille du modèle en mémoire Flash de l'ESP32 : 2+4+2+2+4 octets par nœud + racines
flash_bytes = n_nodes * (2 + 4 + 2 + 2 + 4) + 2 * len(roots)
results["Petit RF (Edge)"].update({
    "noeuds": n_nodes,
    "taille_Flash_Ko_estimee": round(flash_bytes / 1024, 1),
    "ecart_max_C_vs_sklearn": max_diff,
    "MAE_pts_sur_200_exemples_Edge": scores(y["test"][idx], pc_pred[idx])["MAE_pts"],
})
results["Perte due a la compression (MAE test, pts)"] = round(
    results["Petit RF (Edge)"]["test"]["MAE_pts"] - results[fog_name]["test"]["MAE_pts"], 3)
results["Modele retenu pour le Fog"] = fog_name

(HERE / "reports" / "metrics.json").write_text(json.dumps(results, indent=2, ensure_ascii=False))

# ---------------------------------------------------------------------------
# 7. Figures pour le rapport
# ---------------------------------------------------------------------------
names = ["Persistance", "Regression lineaire", "Random Forest", "Petit RF (Edge)"]
maes = [results[m]["test"]["MAE_pts"] for m in names]
plt.figure(figsize=(7, 4))
bars = plt.bar(names, maes, color=["#9aa9bb", "#6c8ebf", "#1f3b5c", "#e0a030"])
plt.bar_label(bars, fmt="%.3f")
plt.ylabel("MAE sur le test (points d'humidité %)")
plt.title(f"Prédiction de l'humidité du sol à +{INFO['horizon_h']} h")
plt.tight_layout()
plt.savefig(HERE / "reports" / "comparaison_modeles.png", dpi=150)

t = parts["test"]
farm1 = (t["farm"] == t["farm"].iloc[0]).to_numpy()
plt.figure(figsize=(10, 4))
plt.plot(t["ts"][farm1] + pd.Timedelta(hours=INFO["horizon_h"]), 100 * y["test"][farm1],
         label="Réel", color="black", lw=1)
plt.plot(t["ts"][farm1] + pd.Timedelta(hours=INFO["horizon_h"]),
         100 * (now["test"] + fog_model.predict(X["test"]))[farm1],
         label=f"Prédit ({fog_name})", color="#1f3b5c", lw=1)
plt.plot(t["ts"][farm1] + pd.Timedelta(hours=INFO["horizon_h"]),
         100 * (now["test"] + small.predict(X["test"]))[farm1],
         label="Prédit (petit RF Edge)", color="#e0a030", lw=1, alpha=0.8)
plt.ylabel("Humidité du sol (%)")
plt.title("Jeu de test, ferme 1 : réel vs prédit")
plt.legend()
plt.tight_layout()
plt.savefig(HERE / "reports" / "predit_vs_reel.png", dpi=150)

# ---------------------------------------------------------------------------
# 8. Résumé à l'écran
# ---------------------------------------------------------------------------
print("\n[IA] Résultats sur le TEST (erreur en points d'humidité %) :")
for m in names:
    r = results[m]["test"]
    print(f"   {m:20s} MAE = {r['MAE_pts']:.3f}   RMSE = {r['RMSE_pts']:.3f}")
print(f"\n[IA] Modèle Fog : {fog_name} -> {fog_path}")
print(f"[IA] Petit RF Edge : {small.n_estimators} arbres, profondeur {small.max_depth}, "
      f"{n_nodes} nœuds, ~{flash_bytes / 1024:.1f} Ko en Flash")
print(f"[IA] Perte due à la compression : "
      f"{results['Perte due a la compression (MAE test, pts)']:+.3f} pts de MAE")
print(f"[IA] Contrôle C vs scikit-learn : écart max = {max_diff:.2e}")
