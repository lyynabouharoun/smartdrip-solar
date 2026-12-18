"""
SmartDrip-Solar - Prédiction de l'humidité du sol dans le Fog (J3, Mbr 1)
=========================================================================

Fait le lien entre les mesures MQTT et le modèle de Mbr 2 (ia/models/model_fog.joblib) :
  1. garde un historique des mesures par zone (humidité, températures),
  2. calcule les 10 entrées du modèle DANS L'ORDRE de d["features"]
     (mêmes définitions que ia/generate_dataset.py),
  3. renvoie l'humidité prévue à H+6 = humidité actuelle + variation prédite.

Si le modèle est absent ou illisible, predict() renvoie None et la décision
se fait sur l'humidité actuelle (decision.py gère ce cas).

TIME_SCALE accélère le temps pour la démo : avec TIME_SCALE=60, « 1 h »
d'historique = 60 s réelles (sinon il faudrait attendre 6 h pour avoir
toutes les variations).
"""

import math
import statistics
import time
from collections import deque

HISTORY_HOURS = 6.5


class SoilPredictor:
    def __init__(self, model_path, time_scale=1.0, clock=time.monotonic):
        self.time_scale = max(float(time_scale), 1e-6)
        self.clock = clock
        self.history = {}           # zone -> deque[(t, soil, soil_temp, air_temp)]
        self.model = None
        self.features = None
        self.horizon_h = 6
        self.error = None
        try:
            import joblib
            bundle = joblib.load(model_path)
            self.model = bundle["model"]
            self.features = list(bundle["features"])
            self.horizon_h = bundle.get("horizon_h", 6)
            self.predicts_delta = bundle.get("predicts", "delta") == "delta"
        except Exception as error:  # fichier absent, version sklearn, etc.
            self.error = f"{type(error).__name__}: {error}"

    @property
    def ready(self):
        return self.model is not None

    def _hours(self, h):
        """Durée « modèle » h exprimée en secondes réelles."""
        return h * 3600.0 / self.time_scale

    def add(self, zone, soil, soil_temp=None, air_temp=None):
        """Ajoute une mesure (appelé à chaque message sensors/soil et sensors/air)."""
        h = self.history.setdefault(zone, deque())
        now = self.clock()
        if soil is None:
            # sensors/air arrives just after sensors/soil: complete the last sample
            if h:
                t, s, st, _ = h[-1]
                h[-1] = (t, s, st, air_temp)
            return
        last = h[-1] if h else (None, None, None, None)
        h.append((
            now,
            soil,
            soil_temp if soil_temp is not None else last[2],
            air_temp if air_temp is not None else last[3],
        ))
        while h and now - h[0][0] > self._hours(HISTORY_HOURS):
            h.popleft()

    def _value_ago(self, zone, hours, index):
        """Valeur la plus récente datant d'au moins `hours` ; sinon la plus ancienne."""
        h = self.history[zone]
        limit = self.clock() - self._hours(hours)
        best = h[0][index]
        for sample in h:
            if sample[0] <= limit:
                best = sample[index]
            else:
                break
        return best

    def history_hours(self, zone):
        h = self.history.get(zone)
        if not h:
            return 0.0
        return (h[-1][0] - h[0][0]) * self.time_scale / 3600.0

    def build_features(self, zone, local_hour):
        """Dictionnaire feature -> valeur pour la dernière mesure de la zone."""
        h = self.history[zone]
        _, soil, soil_temp, air_temp = h[-1]
        if soil_temp is None:
            soil_temp = air_temp if air_temp is not None else 20.0
        if air_temp is None:
            air_temp = soil_temp

        limit = self.clock() - self._hours(3)
        last_3h = [s[1] for s in h if s[0] >= limit]
        std_3h = statistics.stdev(last_3h) if len(last_3h) >= 2 else 0.0
        air_1h = self._value_ago(zone, 1, 3)

        return {
            "soil_moisture": soil,
            "soil_moisture_delta_1h": soil - self._value_ago(zone, 1, 1),
            "soil_moisture_delta_3h": soil - self._value_ago(zone, 3, 1),
            "soil_moisture_delta_6h": soil - self._value_ago(zone, 6, 1),
            "soil_moisture_std_3h": std_3h,
            "soil_temp_c": soil_temp,
            "air_temp_c": air_temp,
            "air_temp_delta_1h": air_temp - (air_1h if air_1h is not None else air_temp),
            "hour_sin": math.sin(2 * math.pi * local_hour / 24),
            "hour_cos": math.cos(2 * math.pi * local_hour / 24),
        }

    def predict(self, zone, local_hour):
        """Humidité prévue à H+6 (0..1), ou None si pas de modèle / pas de mesure."""
        if not self.ready or not self.history.get(zone):
            return None
        feats = self.build_features(zone, local_hour)
        x = [[float(feats[name]) for name in self.features]]
        out = float(self.model.predict(x)[0])
        pred = feats["soil_moisture"] + out if self.predicts_delta else out
        return min(1.0, max(0.0, pred))
