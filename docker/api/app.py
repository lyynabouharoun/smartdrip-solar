"""SmartDrip-Solar REST API (J3, WP4, step 3).

- Reads the MQTT topics smartdrip/# with the "api" account over TLS and keeps
  the latest values + a short history in memory (Member 4's database will
  replace the in-memory history later).
- POST /pump publishes a pump command on smartdrip/<zone>/pump/cmd (QoS 1)
  and refuses it while the pump is in cooldown.
- Every route needs the header  X-API-Key: <API_KEY>.
Swagger documentation: http://localhost:8000/docs
"""
import json
import os
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Literal

import paho.mqtt.client as mqtt
from fastapi import Depends, FastAPI, HTTPException, Query, Security
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field

# ---------- Configuration (from docker-compose / .env) ----------
MQTT_HOST = os.getenv("MQTT_HOST", "mosquitto")
MQTT_PORT = int(os.getenv("MQTT_PORT", "8883"))
MQTT_USER = os.getenv("MQTT_USER", "api")
MQTT_PASS = os.getenv("MQTT_PASS", "")
MQTT_CAFILE = os.getenv("MQTT_CAFILE", "/certs/ca.crt")
API_KEY = os.getenv("API_KEY", "")

# Same rules as the Fog service and the firmware
PUMP_COOLDOWN_SECONDS = int(os.getenv("PUMP_COOLDOWN_SECONDS", "120"))
MAX_PUMP_SECONDS = 600            # firmware limit (MAX_RUN_S)
COMMAND_VALID_MINUTES = 3
HISTORY_SIZE = 500                # messages kept in memory per zone
FMT = "%Y-%m-%dT%H:%M:%SZ"
ROOT = "smartdrip"

# ---------- In-memory state, filled by MQTT ----------
lock = threading.Lock()
zones = {}   # zone -> dict


def zone_state(zone):
    return zones.setdefault(zone, {
        "latest": {},                     # "soil" / "air" / "energy" -> last JSON
        "pump": None,                     # last pump/state JSON
        "online": None,                   # True / False / None (unknown)
        "last_pump_on": None,             # time.monotonic() of last pump_on cmd
        "history": deque(maxlen=HISTORY_SIZE),
    })


def cooldown_remaining(zone):
    """Seconds before the pump may start again. Same rule as the Fog:
    120 s after the last pump_on, whoever sent it (Fog, API or AI)."""
    start = zone_state(zone)["last_pump_on"]
    if start is None:
        return 0
    return max(0, round(PUMP_COOLDOWN_SECONDS - (time.monotonic() - start)))


# ---------- MQTT client ----------
def on_connect(client, userdata, flags, reason_code, properties):
    print(f"[API] MQTT connected: {reason_code}", flush=True)
    if reason_code == 0:
        client.subscribe(f"{ROOT}/#", qos=1)


def on_message(client, userdata, msg):
    parts = msg.topic.split("/")          # smartdrip/<zone>/...
    if len(parts) < 3 or parts[0] != ROOT:
        return
    zone, kind = parts[1], "/".join(parts[2:])
    payload = msg.payload.decode(errors="replace")

    with lock:
        z = zone_state(zone)
        try:
            if kind == "status":
                z["online"] = payload == "online"
            elif kind == "pump/state":
                z["pump"] = json.loads(payload)
            elif kind.startswith("sensors/"):
                data = json.loads(payload)
                name = kind.split("/", 1)[1]          # soil / air / energy
                z["latest"][name] = data
                z["history"].append({"type": name, **data})
            elif kind == "pump/cmd":
                # Commands from the Fog AND from this API start the cooldown
                if json.loads(payload).get("action") == "pump_on":
                    z["last_pump_on"] = time.monotonic()
        except (json.JSONDecodeError, TypeError, ValueError):
            print(f"[API] Invalid message on {msg.topic}", flush=True)


mqttc = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="smartdrip-api")
mqttc.username_pw_set(MQTT_USER, MQTT_PASS)
if MQTT_CAFILE:
    mqttc.tls_set(ca_certs=MQTT_CAFILE)
mqttc.on_connect = on_connect
mqttc.on_message = on_message
mqttc.reconnect_delay_set(min_delay=1, max_delay=10)

# ---------- FastAPI ----------
app = FastAPI(
    title="SmartDrip-Solar API",
    version="1.0",
    description="Latest measurements, history, status and manual pump control.",
)


@app.on_event("startup")
def start_mqtt():
    mqttc.connect_async(MQTT_HOST, MQTT_PORT, keepalive=60)
    mqttc.loop_start()


@app.on_event("shutdown")
def stop_mqtt():
    mqttc.loop_stop()
    mqttc.disconnect()


# --- API key protection ---
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


def check_api_key(key: str = Security(api_key_header)):
    if not API_KEY or key != API_KEY:
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


ZoneParam = Query("zone1", pattern=r"^[a-z0-9_-]{1,20}$", description="Zone id")


# --- Pydantic models (input validation) ---
class PumpCommand(BaseModel):
    zone: str = Field("zone1", pattern=r"^[a-z0-9_-]{1,20}$")
    action: Literal["ON", "OFF"]
    duration_s: int = Field(20, ge=1, le=MAX_PUMP_SECONDS,
                            description="Pump run time (ON only), 1-600 s")


class PumpResponse(BaseModel):
    published: bool
    topic: str
    command: dict


# --- Routes ---
@app.get("/latest", dependencies=[Depends(check_api_key)])
def get_latest(zone: str = ZoneParam):
    """Last soil, air and energy readings of a zone."""
    with lock:
        z = zones.get(zone)
        if not z or not z["latest"]:
            raise HTTPException(404, f"No data received yet for {zone}")
        return {"zone": zone, **z["latest"]}


@app.get("/history", dependencies=[Depends(check_api_key)])
def get_history(zone: str = ZoneParam,
                type: Literal["soil", "air", "energy"] | None = None,
                limit: int = Query(50, ge=1, le=HISTORY_SIZE)):
    """Last N readings kept in memory (database of Member 4 later)."""
    with lock:
        z = zones.get(zone)
        items = list(z["history"]) if z else []
    if type:
        items = [i for i in items if i["type"] == type]
    return {"zone": zone, "count": len(items[-limit:]), "items": items[-limit:]}


@app.get("/status", dependencies=[Depends(check_api_key)])
def get_status(zone: str = ZoneParam):
    """ESP32 online/offline, pump state, cooldown and broker connection."""
    with lock:
        z = zone_state(zone)
        return {
            "zone": zone,
            "mqtt_connected": mqttc.is_connected(),
            "esp32_online": z["online"],
            "pump": z["pump"],
            "cooldown_remaining_s": cooldown_remaining(zone),
        }


@app.post("/pump", response_model=PumpResponse,
          dependencies=[Depends(check_api_key)])
def post_pump(cmd: PumpCommand):
    """Manual pump command. ON is refused (409) during the cooldown."""
    if not mqttc.is_connected():
        raise HTTPException(503, "Not connected to the MQTT broker")

    with lock:
        remaining = cooldown_remaining(cmd.zone)
    if cmd.action == "ON" and remaining > 0:
        raise HTTPException(409, f"Pump cooldown active: {remaining} s remaining")

    now = datetime.now(timezone.utc)
    command = {
        "cmd_id": "a-" + now.strftime("%H%M%S"),
        "action": "pump_on" if cmd.action == "ON" else "pump_off",
        "max_s": cmd.duration_s,
        "valid_until": (now + timedelta(minutes=COMMAND_VALID_MINUTES)).strftime(FMT),
        "source": "api",
    }
    topic = f"{ROOT}/{cmd.zone}/pump/cmd"
    info = mqttc.publish(topic, json.dumps(command), qos=1, retain=False)
    info.wait_for_publish(timeout=5)
    if not info.is_published():
        raise HTTPException(504, "Broker did not acknowledge the command")

    return {"published": True, "topic": topic, "command": command}
