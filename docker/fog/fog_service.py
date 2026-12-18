"""SmartDrip-Solar Fog service (J3).

WP4 (Mbr 3): MQTT over TLS with the "fog" account, topics smartdrip/<zone>/...
Task 1 (Mbr 1): energy-aware AI decision.
  sensors/soil + sensors/air -> history -> AI prediction at H+6 (predictor.py)
  sensors/energy             -> solar power + battery SoC
  -> decide() (decision.py)  -> pump/cmd (QoS 1, max_s = computed duration)
  -> every decision is published on smartdrip/<zone>/decision (for the
     database and the dashboard of Mbr 4).
"""
import json
import os
import time
from datetime import datetime, timedelta, timezone

import paho.mqtt.client as mqtt

from decision import DecisionInput, decide, soc_from_voltage
from predictor import SoilPredictor

BROKER = os.getenv("MQTT_HOST", "mosquitto")
PORT = int(os.getenv("MQTT_PORT", "8883"))
MQTT_USER = os.getenv("MQTT_USER", "fog")
MQTT_PASS = os.getenv("MQTT_PASS", "")
MQTT_CAFILE = os.getenv("MQTT_CAFILE", "/certs/ca.crt")

MODEL_PATH = os.getenv("MODEL_PATH", "/models/model_fog.joblib")
TIME_SCALE = float(os.getenv("TIME_SCALE", "1"))         # 60 = 1 h of history in 1 min (demo)
UTC_OFFSET_H = float(os.getenv("UTC_OFFSET_H", "1"))     # Algeria = UTC+1
SIM_HOUR = os.getenv("SIM_HOUR", "")                     # force the hour (demo: "22" = night)
RAIN_EXPECTED = os.getenv("RAIN_EXPECTED", "0") == "1"   # no weather source yet
ACCEPTED_NODES = os.getenv("ACCEPTED_NODES", "esp32-01,esp32-sim").split(",")

# J3 topic tree: smartdrip/<zone>/...
ROOT = "smartdrip"
SUBSCRIPTIONS = [
    (f"{ROOT}/+/sensors/#", 1),
    (f"{ROOT}/+/pump/state", 1),
    (f"{ROOT}/+/status", 1),
    (f"{ROOT}/+/pump/cmd", 1),   # see API commands too (shared cooldown)
]

COMMAND_VALID_MINUTES = 3
PUMP_COOLDOWN_SECONDS = int(os.getenv("PUMP_COOLDOWN_SECONDS", "120"))
FMT = "%Y-%m-%dT%H:%M:%SZ"

predictor = SoilPredictor(MODEL_PATH, time_scale=TIME_SCALE)

# Per-zone state, filled from MQTT messages.
zones = {}


def zone_state(zone):
    return zones.setdefault(zone, {
        "pump_on": False, "online": False, "last_pump_start": None,
        "soil": None,       # last sensors/soil JSON
        "energy": None,     # last sensors/energy JSON
        "last_rule": None,
    })


def cooldown_remaining(zone):
    """Seconds left before the pump of this zone may start again (0 = free).
    Same rule as the REST API: 120 s after the last pump_on, whoever sent it."""
    start = zone_state(zone)["last_pump_start"]
    if start is None:
        return 0
    return max(0, PUMP_COOLDOWN_SECONDS - (time.monotonic() - start))


def local_hour():
    if SIM_HOUR != "":
        return int(SIM_HOUR) % 24
    now = datetime.now(timezone.utc) + timedelta(hours=UTC_OFFSET_H)
    return now.hour


def battery_soc(energy):
    """SoC sent by the node if present, otherwise estimated from batt_v."""
    if energy.get("soc") is not None:
        return float(energy["soc"])
    return soc_from_voltage(float(energy["batt_v"]))


def send_pump_command(client, zone, action, esp_timestamp, max_s, source="ia"):
    try:
        esp_time = datetime.strptime(esp_timestamp, FMT).replace(tzinfo=timezone.utc)
        # ESP32 clock not synced yet (NTP failed, ts = 1970...):
        # fall back to the Fog's own UTC clock.
        if esp_time.year < 2020:
            esp_time = datetime.now(timezone.utc)
        valid_until = (esp_time + timedelta(minutes=COMMAND_VALID_MINUTES)).strftime(FMT)

        cmd = {
            "cmd_id": "c-" + datetime.now(timezone.utc).strftime("%H%M%S"),
            "action": action,
            "max_s": int(max_s),
            "valid_until": valid_until,
            "source": source,
        }

        # QoS 1, NOT retained: an old command must never be replayed.
        info = client.publish(f"{ROOT}/{zone}/pump/cmd", json.dumps(cmd), qos=1, retain=False)
        if info.rc == mqtt.MQTT_ERR_SUCCESS:
            print(f"[FOG] {zone} command published: {cmd}", flush=True)
            return True
        print(f"[FOG] {zone} command publish failed: {info.rc}", flush=True)
        return False

    except (ValueError, TypeError) as error:
        print(f"[FOG] Cannot create command: {error}", flush=True)
        return False


def run_decision(client, zone):
    """Called on every sensors/energy message (last message of an ESP32 cycle)."""
    state = zone_state(zone)
    soil, energy = state["soil"], state["energy"]
    if soil is None or energy is None:
        return

    hour = local_hour()
    pred = predictor.predict(zone, hour)
    x = DecisionInput(
        soil_now=float(soil["soil_moisture"]),
        soil_pred=pred,
        pv_w=float(energy.get("pv_w", 0.0)),
        soc=battery_soc(energy),
        hour=hour,
        pump_on=state["pump_on"],
        cooldown_remaining_s=cooldown_remaining(zone),
        rain_expected=RAIN_EXPECTED,
    )
    t0 = time.perf_counter()
    d = decide(x)
    decide_ms = (time.perf_counter() - t0) * 1000

    pred_txt = f"{pred:.2f}" if pred is not None else "n/a"
    print(f"[FOG] {zone} soil={x.soil_now:.2f} pred6h={pred_txt} pv={x.pv_w:.1f}W "
          f"soc={x.soc:.0f}% h={hour} -> {d.action} {d.duration_s}s [{d.rule}] {d.reason}",
          flush=True)

    sent = False
    if d.action in ("pump_on", "pump_off"):
        sent = send_pump_command(client, zone, d.action, soil["ts"], d.duration_s)
        if sent and d.action == "pump_on":
            state["last_pump_start"] = time.monotonic()

    # Decision log for the database / dashboard (Mbr 4). Retained: last decision.
    record = {
        "ts": datetime.now(timezone.utc).strftime(FMT),
        "soil_now": x.soil_now, "soil_pred_6h": round(pred, 3) if pred is not None else None,
        "pv_w": x.pv_w, "soc": round(x.soc, 1), "hour": hour,
        "pump_on": x.pump_on, "cooldown_s": round(x.cooldown_remaining_s),
        "rain_expected": x.rain_expected,
        "action": d.action, "duration_s": d.duration_s,
        "rule": d.rule, "reason": d.reason, "command_sent": sent,
        "model": predictor.ready, "history_h": round(predictor.history_hours(zone), 2),
        "decide_ms": round(decide_ms, 3),
    }
    client.publish(f"{ROOT}/{zone}/decision", json.dumps(record, ensure_ascii=False),
                   qos=1, retain=True)
    state["last_rule"] = d.rule


def on_connect(client, userdata, flags, reason_code, properties):
    if reason_code == 0:
        print(f"[FOG] Connected to MQTT broker: {BROKER}:{PORT}", flush=True)
        client.subscribe(SUBSCRIPTIONS)
        print(f"[FOG] Subscribed to {[t for t, _ in SUBSCRIPTIONS]}", flush=True)
    else:
        print(f"[FOG] Connection failed: {reason_code}", flush=True)


def on_message(client, userdata, msg):
    parts = msg.topic.split("/")  # smartdrip/<zone>/...
    if len(parts) < 3 or parts[0] != ROOT:
        return
    zone, kind = parts[1], "/".join(parts[2:])
    payload = msg.payload.decode(errors="replace")

    try:
        if kind == "status":
            zone_state(zone)["online"] = payload == "online"
            print(f"[FOG] {zone} ESP32 is {payload}", flush=True)

        elif kind == "pump/state":
            zone_state(zone)["pump_on"] = bool(json.loads(payload)["pump_on"])

        elif kind == "pump/cmd":
            # A pump_on from any source (Fog, REST API, AI) starts the cooldown
            if json.loads(payload).get("action") == "pump_on":
                zone_state(zone)["last_pump_start"] = time.monotonic()

        elif kind.startswith("sensors/"):
            data = json.loads(payload)
            if data.get("node") not in ACCEPTED_NODES:
                print(f"[FOG] Unknown node {data.get('node')}: ignored", flush=True)
                return
            state = zone_state(zone)

            if kind == "sensors/soil":
                state["soil"] = data
                predictor.add(zone, float(data["soil_moisture"]),
                              soil_temp=data.get("soil_temp_c"))
            elif kind == "sensors/air":
                predictor.add(zone, None, air_temp=data.get("air_temp_c"))
            elif kind == "sensors/energy":
                state["energy"] = data
                run_decision(client, zone)

    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        print(f"[FOG] Invalid message on {msg.topic}: {error}", flush=True)


if __name__ == "__main__":
    if predictor.ready:
        print(f"[FOG] AI model loaded: {MODEL_PATH} "
              f"(H+{predictor.horizon_h}, TIME_SCALE={TIME_SCALE})", flush=True)
    else:
        print(f"[FOG] AI model NOT loaded ({predictor.error}): "
              f"decision on current moisture only", flush=True)

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="smartdrip-fog")
    client.username_pw_set(MQTT_USER, MQTT_PASS)
    if MQTT_CAFILE:
        client.tls_set(ca_certs=MQTT_CAFILE)

    client.on_connect = on_connect
    client.on_message = on_message
    client.reconnect_delay_set(min_delay=1, max_delay=10)

    print("[FOG] Starting Fog service...", flush=True)
    client.connect(BROKER, PORT, keepalive=60)
    client.loop_forever()
