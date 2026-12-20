
"""SmartDrip-Solar REST API (J3, WP5 / Mbr4).

- Reads MQTT topics smartdrip/# with the "api" account over TLS.
- Stores measurements, predictions, decisions, commands and system state in SQLite.
- Restores latest values, history and pump cooldown after an API restart.
- POST /pump publishes a pump command on smartdrip/<zone>/pump/cmd (QoS 1)
  and refuses it while the pump is in cooldown.
- Every route needs the header X-API-Key: <API_KEY>.
Swagger documentation: http://localhost:8000/docs
"""

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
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
MAX_PUMP_SECONDS = 600
COMMAND_VALID_MINUTES = 3
HISTORY_SIZE = 500
FMT = "%Y-%m-%dT%H:%M:%SZ"
ROOT = "smartdrip"

# Mbr4: persistent database path (Docker volume)
DB_PATH = os.getenv("DB_PATH", "/data/smartdrip.db")


# ---------- Shared in-memory state ----------
lock = threading.RLock()
zones = {}


# ---------- SQLite database ----------
@contextmanager
def get_db():
    """Open a database connection and always close it after use."""
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)

    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row

    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_database():
    """Create Mbr4 tables if they do not already exist."""
    with get_db() as conn:
        conn.execute("PRAGMA journal_mode=WAL")

        conn.executescript("""
            CREATE TABLE IF NOT EXISTS measurements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                zone TEXT NOT NULL,
                measurement_type TEXT NOT NULL,
                payload TEXT NOT NULL,
                received_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_measurements_zone_id
                ON measurements(zone, id DESC);

            CREATE TABLE IF NOT EXISTS predictions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                zone TEXT NOT NULL,
                prediction_type TEXT NOT NULL,
                payload TEXT NOT NULL,
                received_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_predictions_zone_id
                ON predictions(zone, id DESC);

            CREATE TABLE IF NOT EXISTS decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                zone TEXT NOT NULL,
                payload TEXT NOT NULL,
                received_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_decisions_zone_id
                ON decisions(zone, id DESC);

            CREATE TABLE IF NOT EXISTS commands (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                zone TEXT NOT NULL,
                topic TEXT NOT NULL,
                payload TEXT NOT NULL,
                received_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_commands_zone_id
                ON commands(zone, id DESC);

            CREATE TABLE IF NOT EXISTS system_state (
                zone TEXT PRIMARY KEY,
                online INTEGER,
                pump_json TEXT,
                last_pump_on REAL
            );
        """)


def zone_state(zone):
    return zones.setdefault(zone, {
        "latest": {},
        "pump": None,
        "online": None,
        "last_pump_on": None,
        # ESP32 clock minus API clock (s), from the last sensor "ts".
        # The Wokwi ESP32 clock can be hours away from the PC clock, so
        # valid_until of manual commands is written in the ESP32's own time
        # (same idea as the Fog, which uses the ESP32 timestamp).
        "clock_offset_s": 0.0,
    })


def esp32_clock_offset(esp_ts, received_at):
    """Seconds between the ESP32 timestamp and the API clock, or None if the
    ESP32 clock is not synced (ts = 1970...) or the timestamp is unreadable."""
    try:
        esp_time = datetime.strptime(esp_ts, FMT).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    if esp_time.year < 2020:
        return None
    return esp_time.timestamp() - received_at


def save_system_state(zone):
    """Persist the latest online status, pump state and cooldown timestamp."""
    z = zone_state(zone)

    with get_db() as conn:
        conn.execute("""
            INSERT INTO system_state(zone, online, pump_json, last_pump_on)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(zone) DO UPDATE SET
                online = excluded.online,
                pump_json = excluded.pump_json,
                last_pump_on = excluded.last_pump_on
        """, (
            zone,
            None if z["online"] is None else int(z["online"]),
            json.dumps(z["pump"]) if z["pump"] is not None else None,
            z["last_pump_on"],
        ))


def load_saved_state():
    """Restore saved system state and latest measurements after restart."""
    with get_db() as conn:
        # Restore pump state, online status and cooldown timestamp.
        state_rows = conn.execute(
            "SELECT * FROM system_state"
        ).fetchall()

        for row in state_rows:
            z = zone_state(row["zone"])
            z["online"] = (
                None if row["online"] is None
                else bool(row["online"])
            )
            z["pump"] = (
                json.loads(row["pump_json"])
                if row["pump_json"] else None
            )
            z["last_pump_on"] = row["last_pump_on"]

        # Restore the latest measurement of each type for each zone.
        latest_rows = conn.execute("""
            SELECT m.zone, m.measurement_type, m.payload
            FROM measurements AS m
            INNER JOIN (
                SELECT zone, measurement_type, MAX(id) AS max_id
                FROM measurements
                GROUP BY zone, measurement_type
            ) AS latest
            ON m.id = latest.max_id
        """).fetchall()

        for row in latest_rows:
            zone_state(row["zone"])["latest"][
                row["measurement_type"]
            ] = json.loads(row["payload"])


def cooldown_remaining(zone):
    """Seconds remaining after the last pump_on command."""
    start = zone_state(zone)["last_pump_on"]

    if start is None:
        return 0

    # Use wall-clock time so the timestamp survives process restarts.
    return max(
        0,
        round(PUMP_COOLDOWN_SECONDS - (time.time() - start))
    )


# ---------- MQTT client ----------
def on_connect(client, userdata, flags, reason_code, properties):
    print(f"[API] MQTT connected: {reason_code}", flush=True)

    if reason_code == 0:
        client.subscribe(f"{ROOT}/#", qos=1)


def on_message(client, userdata, msg):
    parts = msg.topic.split("/")

    if len(parts) < 3 or parts[0] != ROOT:
        return

    zone, kind = parts[1], "/".join(parts[2:])
    payload = msg.payload.decode(errors="replace")
    received_at = time.time()

    try:
        with lock:
            z = zone_state(zone)

            if kind == "status":
                z["online"] = payload == "online"
                save_system_state(zone)

            elif kind == "pump/state":
                z["pump"] = json.loads(payload)
                save_system_state(zone)

            elif kind.startswith("sensors/"):
                data = json.loads(payload)
                name = kind.split("/", 1)[1]

                with get_db() as conn:
                    conn.execute("""
                        INSERT INTO measurements
                        (zone, measurement_type, payload, received_at)
                        VALUES (?, ?, ?, ?)
                    """, (
                        zone,
                        name,
                        json.dumps(data),
                        received_at,
                    ))

                z["latest"][name] = data

                offset = esp32_clock_offset(data.get("ts"), received_at)
                if offset is not None:
                    z["clock_offset_s"] = offset

            # Prediction messages are stored separately from measurements.
            # Supported topics:
            # smartdrip/<zone>/prediction
            # smartdrip/<zone>/predictions/<type>
            # smartdrip/<zone>/edge/prediction (ESP32 Edge AI, Mbr 5)
            elif (kind == "prediction" or kind == "edge/prediction"
                  or kind.startswith("predictions/")):
                data = json.loads(payload)

                with get_db() as conn:
                    conn.execute("""
                        INSERT INTO predictions
                        (zone, prediction_type, payload, received_at)
                        VALUES (?, ?, ?, ?)
                    """, (
                        zone,
                        kind,
                        json.dumps(data),
                        received_at,
                    ))

            # Store decisions published by the Fog component.
            # Topic: smartdrip/<zone>/decision
            elif kind == "decision":
                data = json.loads(payload)

                with get_db() as conn:
                    conn.execute("""
                        INSERT INTO decisions
                        (zone, payload, received_at)
                        VALUES (?, ?, ?)
                    """, (
                        zone,
                        json.dumps(data),
                        received_at,
                    ))

            elif kind == "pump/cmd":
                command = json.loads(payload)

                with get_db() as conn:
                    conn.execute("""
                        INSERT INTO commands
                        (zone, topic, payload, received_at)
                        VALUES (?, ?, ?, ?)
                    """, (
                        zone,
                        msg.topic,
                        json.dumps(command),
                        received_at,
                    ))

                # Commands from Fog, API or AI start the cooldown.
                if command.get("action") == "pump_on":
                    z["last_pump_on"] = received_at
                    save_system_state(zone)

    except (json.JSONDecodeError, TypeError, ValueError, KeyError) as error:
        print(
            f"[API] Invalid message on {msg.topic}: {error}",
            flush=True,
        )

    except sqlite3.Error as error:
        print(f"[API] SQLite error: {error}", flush=True)


mqttc = mqtt.Client(
    mqtt.CallbackAPIVersion.VERSION2,
    client_id="smartdrip-api",
)
mqttc.username_pw_set(MQTT_USER, MQTT_PASS)

if MQTT_CAFILE:
    mqttc.tls_set(ca_certs=MQTT_CAFILE)

mqttc.on_connect = on_connect
mqttc.on_message = on_message
mqttc.reconnect_delay_set(min_delay=1, max_delay=10)


# ---------- FastAPI ----------
app = FastAPI(
    title="SmartDrip-Solar API",
    version="1.1",
    description=(
        "Latest measurements, persistent history, predictions, "
        "decisions, commands, status and manual pump control."
    ),
)


@app.on_event("startup")
def start_services():
    init_database()
    load_saved_state()

    mqttc.connect_async(MQTT_HOST, MQTT_PORT, keepalive=60)
    mqttc.loop_start()


@app.on_event("shutdown")
def stop_services():
    mqttc.loop_stop()
    mqttc.disconnect()


# ---------- API key protection ----------
api_key_header = APIKeyHeader(
    name="X-API-Key",
    auto_error=False,
)


def check_api_key(key: str = Security(api_key_header)):
    if not API_KEY or key != API_KEY:
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing API key",
        )


ZoneParam = Query(
    "zone1",
    pattern=r"^[a-z0-9_-]{1,20}$",
    description="Zone id",
)


# ---------- Pydantic models ----------
class PumpCommand(BaseModel):
    zone: str = Field(
        "zone1",
        pattern=r"^[a-z0-9_-]{1,20}$",
    )
    action: Literal["ON", "OFF"]
    duration_s: int = Field(
        20,
        ge=1,
        le=MAX_PUMP_SECONDS,
        description="Pump run time (ON only), 1-600 s",
    )


class PumpResponse(BaseModel):
    published: bool
    topic: str
    command: dict


# ---------- Routes ----------
@app.get("/latest", dependencies=[Depends(check_api_key)])
def get_latest(zone: str = ZoneParam):
    """Last soil, air and energy readings of a zone."""
    with lock:
        z = zones.get(zone)

        if not z or not z["latest"]:
            raise HTTPException(
                404,
                f"No data received yet for {zone}",
            )

        return {"zone": zone, **z["latest"]}


@app.get("/history", dependencies=[Depends(check_api_key)])
def get_history(
    zone: str = ZoneParam,
    type: Literal["soil", "air", "energy"] | None = None,
    limit: int = Query(50, ge=1, le=HISTORY_SIZE),
):
    """Last N measurements read from persistent SQLite storage."""
    with get_db() as conn:
        if type:
            rows = conn.execute("""
                SELECT measurement_type, payload
                FROM measurements
                WHERE zone = ? AND measurement_type = ?
                ORDER BY id DESC
                LIMIT ?
            """, (zone, type, limit)).fetchall()
        else:
            rows = conn.execute("""
                SELECT measurement_type, payload
                FROM measurements
                WHERE zone = ?
                ORDER BY id DESC
                LIMIT ?
            """, (zone, limit)).fetchall()

    items = [
        {
            "type": row["measurement_type"],
            **json.loads(row["payload"]),
        }
        for row in reversed(rows)
    ]

    return {
        "zone": zone,
        "count": len(items),
        "items": items,
    }


@app.get("/predictions", dependencies=[Depends(check_api_key)])
def get_predictions(
    zone: str = ZoneParam,
    limit: int = Query(50, ge=1, le=500),
):
    """Last predictions received from the AI component over MQTT."""
    with get_db() as conn:
        rows = conn.execute("""
            SELECT prediction_type, payload, received_at
            FROM predictions
            WHERE zone = ?
            ORDER BY id DESC
            LIMIT ?
        """, (zone, limit)).fetchall()

    return {
        "zone": zone,
        "count": len(rows),
        "items": [
            {
                "type": row["prediction_type"],
                "received_at": row["received_at"],
                **json.loads(row["payload"]),
            }
            for row in reversed(rows)
        ],
    }


@app.get("/decisions", dependencies=[Depends(check_api_key)])
def get_decisions(
    zone: str = ZoneParam,
    limit: int = Query(50, ge=1, le=500),
):
    """Last decisions received from the Fog component over MQTT."""
    with get_db() as conn:
        rows = conn.execute("""
            SELECT payload, received_at
            FROM decisions
            WHERE zone = ?
            ORDER BY id DESC
            LIMIT ?
        """, (zone, limit)).fetchall()

    return {
        "zone": zone,
        "count": len(rows),
        "items": [
            {
                "received_at": row["received_at"],
                **json.loads(row["payload"]),
            }
            for row in reversed(rows)
        ],
    }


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
            "esp32_clock_offset_s": round(z["clock_offset_s"]),
        }


@app.get("/commands", dependencies=[Depends(check_api_key)])
def get_commands(
    zone: str = ZoneParam,
    limit: int = Query(50, ge=1, le=500),
):
    """Last pump commands received through MQTT."""
    with get_db() as conn:
        rows = conn.execute("""
            SELECT topic, payload, received_at
            FROM commands
            WHERE zone = ?
            ORDER BY id DESC
            LIMIT ?
        """, (zone, limit)).fetchall()

    return {
        "zone": zone,
        "count": len(rows),
        "items": [
            {
                "topic": row["topic"],
                "received_at": row["received_at"],
                "command": json.loads(row["payload"]),
            }
            for row in reversed(rows)
        ],
    }


@app.post(
    "/pump",
    response_model=PumpResponse,
    dependencies=[Depends(check_api_key)],
)
def post_pump(cmd: PumpCommand):
    """Manual pump command. ON is refused during the cooldown."""
    if not mqttc.is_connected():
        raise HTTPException(
            503,
            "Not connected to the MQTT broker",
        )

    with lock:
        remaining = cooldown_remaining(cmd.zone)
        offset = zone_state(cmd.zone)["clock_offset_s"]

    if cmd.action == "ON" and remaining > 0:
        raise HTTPException(
            409,
            f"Pump cooldown active: {remaining} s remaining",
        )

    now = datetime.now(timezone.utc)
    esp_now = now + timedelta(seconds=offset)   # ESP32 clock

    command = {
        "cmd_id": "a-" + now.strftime("%H%M%S"),
        "action": "pump_on" if cmd.action == "ON" else "pump_off",
        "max_s": cmd.duration_s,
        "valid_until": (
            esp_now + timedelta(minutes=COMMAND_VALID_MINUTES)
        ).strftime(FMT),
        "source": "api",
    }

    topic = f"{ROOT}/{cmd.zone}/pump/cmd"

    info = mqttc.publish(
        topic,
        json.dumps(command),
        qos=1,
        retain=False,
    )

    info.wait_for_publish(timeout=5)

    if not info.is_published():
        raise HTTPException(
            504,
            "Broker did not acknowledge the command",
        )

    return {
        "published": True,
        "topic": topic,
        "command": command,
    }
