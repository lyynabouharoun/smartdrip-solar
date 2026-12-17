
import json
import sys
import time
from pathlib import Path
from datetime import datetime, timedelta, timezone

import paho.mqtt.client as mqtt

# Usage:
# python simulation\send_command.py pump_on 20 3
# python simulation\send_command.py pump_off

action = sys.argv[1] if len(sys.argv) > 1 else "pump_on"
max_s = int(sys.argv[2]) if len(sys.argv) > 2 else 20
valid_min = float(sys.argv[3]) if len(sys.argv) > 3 else 3

BROKER = "broker.hivemq.com"
PORT = 1883

ZONE = "zone1"
TOPIC_CMD = f"smartdrip/{ZONE}/pump/cmd"



CACHE_FILE = Path(__file__).resolve().parent / "latest_telemetry.json"
FMT = "%Y-%m-%dT%H:%M:%SZ"

# Read the latest ESP32 timestamp
try:
    cache = json.loads(CACHE_FILE.read_text())

    esp_ts = datetime.strptime(
        cache["ts"], FMT
    ).replace(tzinfo=timezone.utc)

    elapsed = time.monotonic() - cache["received_monotonic"]

    if elapsed < 0 or elapsed > 30:
        raise ValueError("Telemetry cache is too old")

    # Estimate current ESP32 time
    base = esp_ts + timedelta(seconds=elapsed)

except (OSError, KeyError, ValueError, TypeError) as error:
    print("ERROR: Cannot use a fresh ESP32 timestamp.")
    print(error)
    print("Keep mqtt_sub.py running and wait for telemetry.")
    sys.exit(1)

valid_until = (
    base + timedelta(minutes=valid_min)
).strftime(FMT)

cmd = {
    "cmd_id": "c-" + datetime.now().strftime("%H%M%S"),
    "action": action,
    "max_s": max_s,
    "valid_until": valid_until,
    "source": "fog",
}

client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)

print("Connecting to MQTT broker...")
client.connect(BROKER, PORT, keepalive=60)
client.loop_start()

info = client.publish(
    TOPIC_CMD,
    json.dumps(cmd),
    qos=1
)

info.wait_for_publish(timeout=5)

if not info.is_published():
    print("ERROR: Command was not confirmed as published.")
else:
    print("ESP32 estimated clock:", base.strftime(FMT))
    print("Sent:", cmd)

client.disconnect()
client.loop_stop()
