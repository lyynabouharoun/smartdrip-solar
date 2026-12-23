"""Unit tests of the REST API (no broker needed).

Run from docker/api:  python -m pytest -q
"""
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["API_KEY"] = "test-key"
os.environ["MQTT_CAFILE"] = ""          # no TLS setup at import time

import app as api                       # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

KEY = {"X-API-Key": "test-key"}


class FakeMsg:
    def __init__(self, topic, payload):
        self.topic = topic
        self.payload = json.dumps(payload).encode()


class FakeInfo:
    def wait_for_publish(self, timeout=None):
        pass

    def is_published(self):
        return True


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(api, "DB_PATH", str(tmp_path / "test.db"))
    api.zones.clear()
    api.init_database()
    published = []
    monkeypatch.setattr(api.mqttc, "is_connected", lambda: True)
    monkeypatch.setattr(api.mqttc, "publish",
                        lambda topic, payload, qos, retain: published.append(
                            (topic, json.loads(payload))) or FakeInfo())
    c = TestClient(api.app)             # no "with": startup (MQTT) not run
    c.published = published
    return c


def esp_ts(offset_s):
    t = datetime.now(timezone.utc) + timedelta(seconds=offset_s)
    return t.strftime(api.FMT)


def valid_until_delta(cmd):
    """valid_until minus the API clock, in seconds."""
    vu = datetime.strptime(cmd["valid_until"], api.FMT).replace(tzinfo=timezone.utc)
    return vu.timestamp() - time.time()


def test_api_key_required(client):
    assert client.get("/status").status_code == 401
    assert client.get("/status", headers={"X-API-Key": "bad"}).status_code == 401
    assert client.get("/status", headers=KEY).status_code == 200


def test_valid_until_follows_esp32_clock(client):
    # ESP32 clock 2 h 53 ahead of the PC (seen in the Wokwi tests)
    offset = 2 * 3600 + 53 * 60
    api.on_message(None, None, FakeMsg("smartdrip/zone1/sensors/soil",
                                       {"ts": esp_ts(offset), "node": "esp32-01",
                                        "soil_moisture": 0.3}))
    r = client.post("/pump", headers=KEY, json={"zone": "zone1", "action": "ON"})
    assert r.status_code == 200
    delta = valid_until_delta(r.json()["command"])
    assert abs(delta - (offset + api.COMMAND_VALID_MINUTES * 60)) < 5


def test_valid_until_ignores_unsynced_esp32(client):
    api.on_message(None, None, FakeMsg("smartdrip/zone1/sensors/soil",
                                       {"ts": "1970-01-01T00:00:00Z", "node": "esp32-01",
                                        "soil_moisture": 0.3}))
    r = client.post("/pump", headers=KEY, json={"zone": "zone1", "action": "ON"})
    delta = valid_until_delta(r.json()["command"])
    assert abs(delta - api.COMMAND_VALID_MINUTES * 60) < 5


def test_cooldown_after_pump_on(client):
    api.on_message(None, None, FakeMsg("smartdrip/zone1/pump/cmd",
                                       {"action": "pump_on", "max_s": 20}))
    r = client.post("/pump", headers=KEY, json={"zone": "zone1", "action": "ON"})
    assert r.status_code == 409
    r = client.post("/pump", headers=KEY, json={"zone": "zone1", "action": "OFF"})
    assert r.status_code == 200


def test_edge_prediction_is_stored(client):
    api.on_message(None, None, FakeMsg("smartdrip/zone1/edge/prediction",
                                       {"ts": esp_ts(0), "soil_pred_6h": 0.22}))
    r = client.get("/predictions", headers=KEY)
    assert r.json()["count"] == 1
    assert r.json()["items"][0]["type"] == "edge/prediction"


def test_pump_duration_validated(client):
    r = client.post("/pump", headers=KEY,
                    json={"zone": "zone1", "action": "ON", "duration_s": 601})
    assert r.status_code == 422
