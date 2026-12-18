"""Simulated ESP32 to test the energy-aware AI decision (J3, task 1).

Publishes sensors/soil, sensors/air and sensors/energy like the real firmware,
with chosen soil moisture / battery / solar values, and answers the pump
commands (pump/state), so every rule R1..R9 can be shown without Wokwi.

Usage (from the repository root, stack running):
    set ESP32_MQTT_PASS=<esp32 password>          (cmd)
    python simulation/energy_scenarios.py sec_batterie_pleine
    python simulation/energy_scenarios.py --list

Scenarios use zone "sim" and node "esp32-sim" so they never touch zone1.
"""
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import paho.mqtt.client as mqtt

HOST = os.getenv("MQTT_HOST", "localhost")
PORT = int(os.getenv("MQTT_PORT", "8883"))
USER = os.getenv("MQTT_USER", "esp32")
PASS = os.getenv("ESP32_MQTT_PASS", "")
CAFILE = os.getenv("MQTT_CAFILE", str(
    Path(__file__).resolve().parent.parent / "docker" / "mosquitto" / "certs" / "ca.crt"))
ZONE = os.getenv("ZONE", "sim")
NODE = "esp32-sim"
PERIOD_S = float(os.getenv("PERIOD_S", "5"))

# name: (soil moisture 0..1, battery voltage V, solar power W, description)
SCENARIOS = {
    "sec_batterie_pleine":  (0.20, 12.70, 2.0,  "sol sec + batterie pleine -> pump_on (R6)"),
    "sec_batterie_faible":  (0.25, 11.90, 2.0,  "sol sec + batterie faible + peu de soleil -> report (R8/R9)"),
    "sec_plein_soleil":     (0.25, 11.90, 16.0, "sol sec + batterie faible + plein soleil -> pump_on (R6)"),
    "batterie_critique":    (0.20, 11.50, 0.0,  "SoC < 20 % -> irrigation interdite (R1)"),
    "sol_critique":         (0.10, 11.90, 1.0,  "sol tres sec + batterie faible -> arrosage reduit (R7)"),
    "sol_humide":           (0.75, 12.50, 12.0, "sol humide -> rien, ou pump_off si pompe en marche (R2/R3)"),
    "assechement":          (None, 12.50, 12.0, "le sol seche de 0,45 a 0,15 : anticipation par le modele"),
}

pump_on = False
pump_until = 0.0


def on_message(client, userdata, msg):
    global pump_on, pump_until
    cmd = json.loads(msg.payload)
    print(f"  <- command {cmd['action']} max_s={cmd.get('max_s')} ({cmd.get('source')})")
    if cmd["action"] == "pump_on":
        pump_on, pump_until = True, time.monotonic() + int(cmd.get("max_s", 20))
    else:
        pump_on = False
    client.publish(f"smartdrip/{ZONE}/pump/state", json.dumps({"pump_on": pump_on}),
                   qos=1, retain=True)


def main():
    global pump_on
    if len(sys.argv) < 2 or sys.argv[1] not in SCENARIOS:
        print("Scenarios:")
        for name, s in SCENARIOS.items():
            print(f"  {name:22s} {s[3]}")
        sys.exit(0 if "--list" in sys.argv else 1)

    soil, batt_v, pv_w, desc = SCENARIOS[sys.argv[1]]
    print(f"Scenario: {desc}")

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="smartdrip-esp32-sim")
    client.username_pw_set(USER, PASS)
    client.tls_set(ca_certs=CAFILE)
    client.on_message = on_message
    client.connect(HOST, PORT, keepalive=60)
    client.subscribe(f"smartdrip/{ZONE}/pump/cmd", qos=1)
    client.loop_start()
    client.publish(f"smartdrip/{ZONE}/pump/state", json.dumps({"pump_on": False}),
                   qos=1, retain=True)

    seq = 0
    try:
        while True:
            if pump_on and time.monotonic() > pump_until:      # local timer, like T4
                pump_on = False
                client.publish(f"smartdrip/{ZONE}/pump/state",
                               json.dumps({"pump_on": False}), qos=1, retain=True)
            s = soil if soil is not None else max(0.15, 0.45 - 0.01 * seq)
            ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            base = {"ts": ts, "node": NODE, "seq": seq}
            client.publish(f"smartdrip/{ZONE}/sensors/soil", json.dumps(
                {**base, "soil_moisture": s, "soil_temp_c": 21.0}))
            client.publish(f"smartdrip/{ZONE}/sensors/air", json.dumps(
                {**base, "air_temp_c": 27.0, "air_rh": 40.0}))
            client.publish(f"smartdrip/{ZONE}/sensors/energy", json.dumps(
                {**base, "pv_v": 17.7, "pv_w": pv_w, "pv_a": round(pv_w / 17.7, 2),
                 "batt_v": batt_v, "pump_a": 0.7 if pump_on else 0.0,
                 "flow_lpm": 2.0 if pump_on else 0.0}))
            print(f"  -> soil={s:.2f} batt={batt_v} V pv={pv_w} W pump={pump_on}")
            seq += 1
            time.sleep(PERIOD_S)
    except KeyboardInterrupt:
        pass
    finally:
        client.loop_stop()
        client.disconnect()


if __name__ == "__main__":
    main()
