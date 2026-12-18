"""Tests du calcul des entrées du modèle et de la prédiction (predictor.py).

Le test avec le vrai modèle est sauté si ia/models/model_fog.joblib
ou scikit-learn ne sont pas disponibles.
"""

import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from predictor import SoilPredictor  # noqa: E402

MODEL = os.getenv(
    "MODEL_PATH",
    os.path.join(HERE, "..", "..", "..", "ia", "models", "model_fog.joblib"),
)


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def filled(clock, scale=1.0):
    """7 h d'historique (1 mesure / 15 min) : humidité qui baisse de 0,01 par heure."""
    p = SoilPredictor("absent.joblib", time_scale=scale, clock=clock)
    for i in range(29):
        clock.t = i * 900 / scale
        p.add("z", 0.40 - 0.0025 * i, soil_temp=20.0)
        p.add("z", None, air_temp=25.0 + 0.1 * i)
    return p


def test_sans_modele_predict_renvoie_none():
    p = SoilPredictor("absent.joblib")
    assert not p.ready and p.error
    p.add("z", 0.3)
    assert p.predict("z", 12) is None


def test_features_sur_7h_d_historique():
    clock = FakeClock()
    f = filled(clock).build_features("z", 12)
    assert f["soil_moisture"] == pytest.approx(0.33)
    assert f["soil_moisture_delta_1h"] == pytest.approx(-0.01)
    assert f["soil_moisture_delta_3h"] == pytest.approx(-0.03)
    assert f["soil_moisture_delta_6h"] == pytest.approx(-0.06)
    assert f["air_temp_delta_1h"] == pytest.approx(0.4)
    assert f["soil_moisture_std_3h"] > 0
    assert f["hour_cos"] == pytest.approx(-1)


def test_time_scale_accelere_l_historique():
    clock = FakeClock()
    p = filled(clock, scale=60)          # 7 h « modèle » en 7 min réelles
    assert p.history_hours("z") == pytest.approx(6.5, abs=0.01)  # on garde 6,5 h
    assert p.build_features("z", 12)["soil_moisture_delta_6h"] == pytest.approx(-0.06)


def test_historique_court_pas_d_erreur():
    p = SoilPredictor("absent.joblib")
    p.add("z", 0.3, soil_temp=20)
    f = p.build_features("z", 0)
    assert f["soil_moisture_delta_6h"] == 0 and f["soil_moisture_std_3h"] == 0


def test_vrai_modele_de_mbr2():
    pytest.importorskip("sklearn")
    if not os.path.exists(MODEL):
        pytest.skip("model_fog.joblib introuvable")
    clock = FakeClock()
    p = filled(clock)
    real = SoilPredictor(MODEL, clock=clock)
    assert real.ready, real.error
    real.history = p.history
    pred = real.predict("z", 14)
    assert 0.0 <= pred <= 1.0
    assert abs(pred - 0.33) < 0.15      # variation plausible en 6 h
