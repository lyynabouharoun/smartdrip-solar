import json
import os
import time
from datetime import datetime, timedelta, timezone

import paho.mqtt.client as mqtt

BROKER = os.getenv("MQTT_HOST", "mosquitto")
PORT = int(os.getenv("MQTT_PORT", "8883"))
MQTT_USER = os.getenv("MQTT_USER", "fog")
MQTT_PASS = os.getenv("MQTT_PASS", "")
MQTT_CAFILE = os.getenv("MQTT_CAFILE", "/certs/ca.crt")

# J3 topic tree: smartdrip/<zone>/...
ROOT = "smartdrip"
SUBSCRIPTIONS = [
    (f"{ROOT}/+/sensors/#", 1),
    (f"{ROOT}/+/pump/state", 1),
    (f"{ROOT}/+/status", 1),
    (f"{ROOT}/+/pump/cmd", 1),   # step 3: see API commands too (shared cooldown)
]

DRY_THRESHOLD = 0.30
WET_THRESHOLD = 0.70

MAX_PUMP_SECONDS = 20
COMMAND_VALID_MINUTES = 3
PUMP_COOLDOWN_SECONDS = 120
FMT = "%Y-%m-%dT%H:%M:%SZ"

# Per-zone state, filled from MQTT messages.
# zones["zone1"] = {"pump_on": bool, "online": bool, "last_pump_start": float}
zones = {}


def zone_state(zone):
    return zones.setdefault(
        zone, {"pump_on": False, "online": False, "last_pump_start": None}
    )


def cooldown_remaining(zone):
    """Seconds left before the pump of this zone may start again (0 = free).

    Kept as a separate function so the REST API (step 3) applies the
    same rule as the automatic decision.
    """
    start = zone_state(zone)["last_pump_start"]
    if start is None:
        return 0
    return max(0, PUMP_COOLDOWN_SECONDS - (time.monotonic() - start))


def analyse_soil_moisture(value):
    if value < DRY_THRESHOLD:
        return "DRY"
    elif value > WET_THRESHOLD:
        return "WET"
    return "MODERATE"


def send_pump_command(client, zone, action, esp_timestamp, source="fog"):
    try:
        esp_time = datetime.strptime(esp_timestamp, FMT).replace(
            tzinfo=timezone.utc
        )
        # ESP32 clock not synced yet (NTP failed, ts = 1970...):
        # fall back to the Fog's own UTC clock.
        if esp_time.year < 2020:
            esp_time = datetime.now(timezone.utc)
        valid_until = (
            esp_time + timedelta(minutes=COMMAND_VALID_MINUTES)
        ).strftime(FMT)

        cmd = {
            "cmd_id": "c-" + datetime.now(timezone.utc).strftime("%H%M%S"),
            "action": action,
            "max_s": MAX_PUMP_SECONDS,
            "valid_until": valid_until,
            "source": source,
        }

        # QoS 1, NOT retained: an old command must never be replayed.
        info = client.publish(
            f"{ROOT}/{zone}/pump/cmd", json.dumps(cmd), qos=1, retain=False
        )

        if info.rc == mqtt.MQTT_ERR_SUCCESS:
            print(f"[FOG] {zone} command published: {cmd}", flush=True)
            return True
        print(f"[FOG] {zone} command publish failed: {info.rc}", flush=True)
        return False

    except (ValueError, TypeError) as error:
        print(f"[FOG] Cannot create command: {error}", flush=True)
        return False


def handle_soil(client, zone, data):
    if data.get("node") != "esp32-01":
        print("[FOG] Test/unknown node: analysis only", flush=True)
        return

    state = zone_state(zone)
    soil = float(data["soil_moisture"])
    status = analyse_soil_moisture(soil)
    pump_on = state["pump_on"]

    print(
        f"[FOG] {zone} soil={soil:.2f} status={status} pump={pump_on}",
        flush=True,
    )

    if status == "DRY" and not pump_on:
        remaining = cooldown_remaining(zone)
        if remaining > 0:
            print(f"[FOG] {zone} cooldown active: {remaining:.0f}s", flush=True)
            return
        if send_pump_command(client, zone, "pump_on", data["ts"]):
            state["last_pump_start"] = time.monotonic()

    elif status == "WET" and pump_on:
        send_pump_command(client, zone, "pump_off", data["ts"])

    else:
        print("[FOG] No pump command needed", flush=True)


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

        elif kind == "sensors/soil":
            handle_soil(client, zone, json.loads(payload))

        # sensors/air and sensors/energy are not used by the
        # threshold logic yet (energy-aware decision = Member 1).

    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        print(f"[FOG] Invalid message on {msg.topic}: {error}", flush=True)


client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="smartdrip-fog")
# Step 2: authenticate with the "fog" account and use TLS (port 8883).
client.username_pw_set(MQTT_USER, MQTT_PASS)
if MQTT_CAFILE:
    client.tls_set(ca_certs=MQTT_CAFILE)

client.on_connect = on_connect
client.on_message = on_message
client.reconnect_delay_set(min_delay=1, max_delay=10)

print("[FOG] Starting Fog service...", flush=True)
client.connect(BROKER, PORT, keepalive=60)
client.loop_forever()
