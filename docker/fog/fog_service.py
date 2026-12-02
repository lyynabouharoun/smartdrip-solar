
import json
import os
import time
from datetime import datetime, timedelta, timezone

import paho.mqtt.client as mqtt

BROKER = os.getenv("MQTT_HOST", "mosquitto")
PORT = int(os.getenv("MQTT_PORT", "1883"))

TOPIC = "m2i2a/equipe14/#"
TELEMETRY_TOPIC = "m2i2a/equipe14/edge/telemetry"
COMMAND_TOPIC = "m2i2a/equipe14/fog/command"

DRY_THRESHOLD = 0.30
WET_THRESHOLD = 0.70

MAX_PUMP_SECONDS = 20
COMMAND_VALID_MINUTES = 3
PUMP_COOLDOWN_SECONDS = 120
FMT = "%Y-%m-%dT%H:%M:%SZ"

# Remember the last successful pump_on command
last_pump_start = None


def analyse_soil_moisture(value):
    if value < DRY_THRESHOLD:
        return "DRY"
    elif value > WET_THRESHOLD:
        return "WET"
    return "MODERATE"


def send_pump_command(client, action, esp_timestamp):
    try:
        esp_time = datetime.strptime(
            esp_timestamp, FMT
        ).replace(tzinfo=timezone.utc)

        valid_until = (
            esp_time + timedelta(minutes=COMMAND_VALID_MINUTES)
        ).strftime(FMT)

        cmd = {
            "cmd_id": "c-" + datetime.now(timezone.utc).strftime("%H%M%S"),
            "action": action,
            "max_s": MAX_PUMP_SECONDS,
            "valid_until": valid_until,
            "source": "fog"
        }

        info = client.publish(
            COMMAND_TOPIC,
            json.dumps(cmd),
            qos=1
        )

        if info.rc == mqtt.MQTT_ERR_SUCCESS:
            print(f"[FOG] Command published: {cmd}", flush=True)
            return True
        else:
            print(f"[FOG] Command publish failed: {info.rc}", flush=True)
            return False

    except (ValueError, TypeError) as error:
        print(f"[FOG] Cannot create command: {error}", flush=True)
        return False


def on_connect(client, userdata, flags, reason_code, properties):
    if reason_code == 0:
        print(f"[FOG] Connected to MQTT broker: {BROKER}:{PORT}", flush=True)
        client.subscribe(TOPIC, qos=1)
        print(f"[FOG] Subscribed to {TOPIC}", flush=True)
    else:
        print(f"[FOG] Connection failed: {reason_code}", flush=True)


def on_message(client, userdata, msg):
    global last_pump_start

    if msg.topic != TELEMETRY_TOPIC:
        return

    try:
        data = json.loads(msg.payload.decode(errors="replace"))

        # Only the real ESP32 can trigger pump commands.
        if data.get("node") != "esp32-01":
            print("[FOG] Test/unknown node: analysis only", flush=True)
            return

        soil = float(data["soil_moisture"])
        pump_on = bool(data["pump_on"])
        status = analyse_soil_moisture(soil)

        print(
            f"[FOG] Telemetry | node=esp32-01 | "
            f"soil={soil:.2f} | status={status} | pump={pump_on}",
            flush=True
        )

        if status == "DRY" and not pump_on:

            # Check whether the cooldown has expired.
            if last_pump_start is not None:
                elapsed = time.monotonic() - last_pump_start
                remaining = PUMP_COOLDOWN_SECONDS - elapsed

                if remaining > 0:
                    print(
                        f"[FOG] Pump cooldown active: "
                        f"{remaining:.0f}s remaining",
                        flush=True
                    )
                    return

            # Start pump and record the command time.
            if send_pump_command(client, "pump_on", data["ts"]):
                last_pump_start = time.monotonic()

        elif status == "WET" and pump_on:
            send_pump_command(client, "pump_off", data["ts"])

        else:
            print("[FOG] No pump command needed", flush=True)

    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
        print(f"[FOG] Invalid telemetry: {error}", flush=True)


client = mqtt.Client(
    mqtt.CallbackAPIVersion.VERSION2,
    client_id="smartdrip-fog"
)

client.on_connect = on_connect
client.on_message = on_message
client.reconnect_delay_set(min_delay=1, max_delay=10)

print("[FOG] Starting Fog service...", flush=True)

client.connect(BROKER, PORT, keepalive=60)
client.loop_forever()
