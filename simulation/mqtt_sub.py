
import json
import time
from pathlib import Path

import paho.mqtt.client as mqtt

BROKER = "broker.hivemq.com"
PORT = 1883
TOPIC = "m2i2a/equipe14/#"

CACHE_FILE = Path(__file__).resolve().parent / "latest_telemetry.json"


def on_connect(client, userdata, flags, reason_code, properties=None):
    print(f"\n[CONNECTED] Result: {reason_code}")

    if reason_code == 0:
        client.subscribe(TOPIC, qos=1)
        print(f"[SUBSCRIBED] {TOPIC}")


def on_disconnect(client, userdata, disconnect_flags, reason_code, properties=None):
    print(f"\n[DISCONNECTED] Reason: {reason_code}")


def on_message(client, userdata, msg):
    payload = msg.payload.decode()

    print(f"[MESSAGE] {msg.topic}: {payload}")

    if msg.topic == "m2i2a/equipe14/edge/telemetry":
        try:
            data = json.loads(payload)

            cache = {
                "ts": data["ts"],
                "received_monotonic": time.monotonic()
            }

            CACHE_FILE.write_text(json.dumps(cache))

        except (KeyError, ValueError, OSError) as error:
            print("[CACHE ERROR]", error)


client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)

client.on_connect = on_connect
client.on_disconnect = on_disconnect
client.on_message = on_message

client.reconnect_delay_set(min_delay=1, max_delay=10)

print("Connecting to MQTT broker...")
client.connect(BROKER, PORT, keepalive=60)
client.loop_forever()
