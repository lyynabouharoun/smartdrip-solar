"""SmartDrip-Solar - API Cloud, scénario S1 (le modèle tourne sur un serveur distant).

POST /predict : reçoit les 10 entrées calculées par la passerelle (mêmes définitions que
docker/fog/predictor.py) et renvoie l'humidité du sol prévue à H+6.
Le modèle est le même fichier que dans le Fog (ia/models/model_fog.joblib) : entre S1 et S2,
seul le lieu d'exécution change.
"""
import os
import time
from pathlib import Path

import joblib
from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field

MODEL_PATH = os.getenv(
    "MODEL_PATH", str(Path(__file__).resolve().parent.parent / "ia" / "models" / "model_fog.joblib"))

bundle = joblib.load(MODEL_PATH)
model = bundle["model"]
FEATURES = list(bundle["features"])
HORIZON_H = bundle.get("horizon_h", 6)
PREDICTS_DELTA = bundle.get("predicts", "delta") == "delta"

app = FastAPI(title="SmartDrip-Solar Cloud (S1)")


class Inputs(BaseModel):
    """Les 10 entrées du modèle. Une entrée manquante, inconnue ou non finie -> erreur 422."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    soil_moisture: float = Field(ge=0, le=1)
    soil_moisture_delta_1h: float
    soil_moisture_delta_3h: float
    soil_moisture_delta_6h: float
    soil_moisture_std_3h: float
    soil_temp_c: float
    air_temp_c: float
    air_temp_delta_1h: float
    hour_sin: float
    hour_cos: float


@app.get("/health")
def health():
    return {"status": "ok", "model": type(model).__name__, "horizon_h": HORIZON_H}


@app.post("/predict")
def predict(inputs: Inputs):
    values = inputs.model_dump()
    t0 = time.perf_counter()
    out = float(model.predict([[values[name] for name in FEATURES]])[0])
    inference_ms = (time.perf_counter() - t0) * 1000
    pred = values["soil_moisture"] + out if PREDICTS_DELTA else out
    return {
        "soil_pred_6h": min(1.0, max(0.0, pred)),
        "horizon_h": HORIZON_H,
        "inference_ms": round(inference_ms, 4),
    }
