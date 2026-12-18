"""Test de la chaîne Fog sans broker : messages MQTT simulés -> décision -> commande."""

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
os.environ.setdefault(
    "MODEL_PATH", os.path.join(HERE, "..", "..", "..", "ia", "models", "model_fog.joblib"))
os.environ["SIM_HOUR"] = "12"

import fog_service  # noqa: E402


class Msg:
    def __init__(self, topic, data):
        self.topic = topic
        self.payload = (data if isinstance(data, str) else json.dumps(data)).encode()


class Info:
    rc = 0


class FakeClient:
    def __init__(self):
        self.sent = []

    def publish(self, topic, payload, qos=0, retain=False):
        self.sent.append((topic, json.loads(payload), qos, retain))
        return Info()


def cycle(client, zone, soil, batt_v, pv_w):
    ts = "2026-12-18T11:00:00Z"
    fog_service.on_message(client, None, Msg(f"smartdrip/{zone}/sensors/soil", {
        "ts": ts, "node": "esp32-01", "soil_moisture": soil, "soil_temp_c": 20.0}))
    fog_service.on_message(client, None, Msg(f"smartdrip/{zone}/sensors/air", {
        "ts": ts, "node": "esp32-01", "air_temp_c": 25.0, "air_rh": 50}))
    fog_service.on_message(client, None, Msg(f"smartdrip/{zone}/sensors/energy", {
        "ts": ts, "node": "esp32-01", "pv_w": pv_w, "batt_v": batt_v}))


def commands(client):
    return [p for t, p, q, r in client.sent if t.endswith("pump/cmd")]


def decisions(client):
    return [p for t, p, q, r in client.sent if t.endswith("/decision")]


def test_sol_sec_energie_ok_commande_qos1_avec_duree():
    c = FakeClient()
    cycle(c, "t1", soil=0.20, batt_v=12.4, pv_w=15.0)
    cmd = commands(c)
    assert len(cmd) == 1 and cmd[0]["action"] == "pump_on" and cmd[0]["source"] == "ia"
    assert 10 <= cmd[0]["max_s"] <= 60
    topic, _, qos, retain = [s for s in c.sent if s[0].endswith("pump/cmd")][0]
    assert qos == 1 and retain is False
    assert decisions(c)[-1]["rule"] == "R6"


def test_cooldown_apres_commande():
    c = FakeClient()
    cycle(c, "t2", soil=0.20, batt_v=12.4, pv_w=15.0)
    cycle(c, "t2", soil=0.20, batt_v=12.4, pv_w=15.0)
    assert len(commands(c)) == 1
    assert decisions(c)[-1]["rule"] == "R4"


def test_batterie_basse_peu_de_soleil_report():
    c = FakeClient()
    cycle(c, "t3", soil=0.25, batt_v=11.9, pv_w=2.0)    # SoC ~ 36 %
    assert commands(c) == [] and decisions(c)[-1]["rule"] == "R8"


def test_batterie_critique_arret():
    c = FakeClient()
    fog_service.on_message(c, None, Msg("smartdrip/t4/pump/state", {"pump_on": True}))
    cycle(c, "t4", soil=0.20, batt_v=11.5, pv_w=0.0)    # SoC < 20 %
    assert commands(c)[0]["action"] == "pump_off" and decisions(c)[-1]["rule"] == "R1"


def test_noeud_inconnu_ignore():
    c = FakeClient()
    fog_service.on_message(c, None, Msg("smartdrip/t5/sensors/soil", {
        "ts": "x", "node": "intrus", "soil_moisture": 0.1}))
    assert c.sent == []
