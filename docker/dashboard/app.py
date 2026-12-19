"""SmartDrip-Solar Dashboard (J3, WP5 / Mbr4).

Page Streamlit qui lit uniquement l'API REST (jamais MQTT) :
/status, /latest, /history, /decisions, /commands (+ POST /pump, optionnel)

Configuration par variables d'environnement :
API_URL, API_KEY, ZONE, DISPLAY_TZ, REFRESH_SECONDS.
"""
import os

import pandas as pd
import plotly.graph_objects as go
import requests
import streamlit as st

# ---------- Configuration (docker-compose / .env) ----------
API_URL = os.getenv("API_URL", "http://api:8000").rstrip("/")
API_KEY = os.getenv("API_KEY", "")
ZONE = os.getenv("ZONE", "zone1")
DISPLAY_TZ = os.getenv("DISPLAY_TZ", "UTC")
REFRESH_S = int(os.getenv("REFRESH_SECONDS", "5"))
HEADERS = {"X-API-Key": API_KEY}

st.set_page_config(page_title="SmartDrip-Solar", page_icon="💧", layout="wide")


# ---------- Acces a l'API ----------
class ApiError(Exception):
    """Erreur lisible a afficher a l'utilisateur."""


def api_get(path, **params):
    try:
        r = requests.get(f"{API_URL}{path}", headers=HEADERS,
                         params=params, timeout=5)
    except requests.RequestException as exc:
        raise ApiError(f"API injoignable ({API_URL}) : {exc}") from exc
    if r.status_code == 401:
        raise ApiError("Clé API refusée (401) : vérifie API_KEY dans docker/.env")
    if r.status_code == 404:
        return {}  # aucune donnee recue pour cette zone
    if r.status_code >= 400:
        raise ApiError(f"Erreur {r.status_code} sur {path}")
    try:
        return r.json()
    except ValueError as exc:
        raise ApiError(f"Réponse JSON invalide sur {path}") from exc


def send_pump(action, duration_s):
    try:
        r = requests.post(f"{API_URL}/pump", headers=HEADERS, timeout=10,
                          json={"zone": ZONE, "action": action,
                                "duration_s": duration_s})
    except requests.RequestException as exc:
        st.sidebar.error(f"API injoignable : {exc}")
        return
    if r.status_code == 200:
        cmd_id = r.json().get("command", {}).get("cmd_id", "?")
        st.sidebar.success(f"Commande {action} publiée ({cmd_id})")
    elif r.status_code == 409:
        st.sidebar.warning(r.json().get("detail", "Cooldown actif"))
    else:
        st.sidebar.error(f"Erreur {r.status_code} : {r.text[:150]}")


# ---------- Mise en forme des donnees ----------
def to_df(items):
    """Liste de dicts -> DataFrame trie, avec une colonne 'time' (fuseau local)."""
    df = pd.DataFrame(items)
    if df.empty or "ts" not in df.columns:
        return pd.DataFrame()
    df["time"] = pd.to_datetime(df["ts"], utc=True, errors="coerce")
    df = df.dropna(subset=["time"]).sort_values("time")
    df["time"] = df["time"].dt.tz_convert(DISPLAY_TZ)
    return df


def commands_df(items):
    rows = []
    for it in items:
        c = it.get("command", {})
        rows.append({
            "time": pd.to_datetime(it["received_at"], unit="s", utc=True)
                      .tz_convert(DISPLAY_TZ),
            "action": c.get("action"),
            "durée max (s)": c.get("max_s"),
            "source": c.get("source"),
            "cmd_id": c.get("cmd_id"),
        })
    return pd.DataFrame(rows)


def has(df, col):
    return (not df.empty) and col in df.columns


def fmt(value, spec="{:.2f}", unit=""):
    if value is None or pd.isna(value):
        return "-"
    return spec.format(value) + unit


def show_time(df):
    """Dernieres lignes en premier, heure lisible."""
    out = df.sort_values("time", ascending=False).copy()
    out["time"] = out["time"].dt.strftime("%d/%m %H:%M:%S")
    return out


# ---------- Graphiques ----------
def base_layout(fig, y_title, y_range=None):
    fig.update_layout(height=320, margin=dict(l=10, r=10, t=30, b=10),
                      yaxis_title=y_title, legend=dict(orientation="h"))
    if y_range:
        fig.update_yaxes(range=y_range)
    return fig


def chart_soil(soil, dec):
    fig = go.Figure()
    if has(soil, "soil_moisture"):
        fig.add_trace(go.Scatter(x=soil["time"], y=soil["soil_moisture"],
                                 mode="lines+markers", name="Mesurée"))
    if has(dec, "soil_pred_6h"):
        d = dec.dropna(subset=["soil_pred_6h"])
        if not d.empty:
            fig.add_trace(go.Scatter(
                x=d["time"] + pd.Timedelta(hours=6), y=d["soil_pred_6h"],
                mode="markers", name="Prédite (+6 h)",
                marker=dict(symbol="diamond", size=11)))
    return base_layout(fig, "Humidité du sol (0 à 1)", [0, 1])


def chart_temp(soil, air):
    fig = go.Figure()
    if has(soil, "soil_temp_c"):
        fig.add_trace(go.Scatter(x=soil["time"], y=soil["soil_temp_c"],
                                 mode="lines+markers", name="Sol"))
    if has(air, "air_temp_c"):
        fig.add_trace(go.Scatter(x=air["time"], y=air["air_temp_c"],
                                 mode="lines+markers", name="Air"))
    return base_layout(fig, "Température (°C)")


def chart_line(df, col, name, y_title):
    fig = go.Figure()
    if has(df, col):
        fig.add_trace(go.Scatter(x=df["time"], y=df[col],
                                 mode="lines+markers", name=name))
    return base_layout(fig, y_title)


# ---------- Barre laterale ----------
with st.sidebar:
    st.header("Affichage")
    limit = st.slider("Nombre de points", 20, 500, 100, step=20)
    st.caption(f"Zone : {ZONE} | rafraîchissement : {REFRESH_S} s")
    st.divider()
    st.header("Pompe (manuel)")
    st.caption("Commande publiée par l'API. Un ON est refusé pendant le cooldown.")
    duration = st.slider("Durée (s)", 5, 120, 20, step=5)
    confirm = st.checkbox("Je confirme l'envoi")
    if st.button("Démarrer la pompe", disabled=not confirm):
        send_pump("ON", duration)
    if st.button("Arrêter la pompe", disabled=not confirm):
        send_pump("OFF", duration)


# ---------- Page principale (rafraichie toute seule) ----------
@st.fragment(run_every=REFRESH_S)
def live():
    try:
        status = api_get("/status", zone=ZONE)
        latest = api_get("/latest", zone=ZONE)
        soil = to_df(api_get("/history", zone=ZONE, type="soil",
                             limit=limit).get("items", []))
        air = to_df(api_get("/history", zone=ZONE, type="air",
                            limit=limit).get("items", []))
        energy = to_df(api_get("/history", zone=ZONE, type="energy",
                               limit=limit).get("items", []))
        dec = to_df(api_get("/decisions", zone=ZONE, limit=50).get("items", []))
        cmds = commands_df(api_get("/commands", zone=ZONE,
                                   limit=20).get("items", []))
    except ApiError as exc:
        st.error(str(exc))
        return

    last = dec.iloc[-1] if not dec.empty else None
    now_soil = latest.get("soil", {}).get("soil_moisture")
    now_air = latest.get("air", {})
    now_en = latest.get("energy", {})

    # --- Bandeau de mesures ---
    k = st.columns(6)
    k[0].metric("Humidité sol", fmt(now_soil))
    pred = fmt(last["soil_pred_6h"]) if last is not None and "soil_pred_6h" in last else "-"
    k[1].metric("Prédite (+6 h)", pred)
    k[2].metric("Temp. sol", fmt(latest.get("soil", {}).get("soil_temp_c"),
                                 "{:.1f}", " °C"))
    k[3].metric("Temp. air", fmt(now_air.get("air_temp_c"), "{:.1f}", " °C"))
    k[4].metric("Puissance PV", fmt(now_en.get("pv_w"), "{:.1f}", " W"))
    if last is not None and "soc" in last:
        batt = fmt(last["soc"], "{:.0f}", " %")
    else:
        batt = fmt(now_en.get("batt_v"), "{:.2f}", " V")
    k[5].metric("Batterie", batt)

    if not latest:
        st.info("Aucune mesure reçue pour cette zone. Lance le test "
                "d'intégration (test_integration.ps1), puis attends quelques secondes.")

    # --- Humidite et temperatures ---
    c1, c2 = st.columns(2)
    with c1:
        st.subheader("Humidité du sol : mesurée et prédite")
        st.plotly_chart(chart_soil(soil, dec), use_container_width=True)
        st.caption("Chaque point prédit est placé 6 h après la décision qui l'a produit.")
    with c2:
        st.subheader("Températures")
        st.plotly_chart(chart_temp(soil, air), use_container_width=True)

    # --- Solaire et batterie ---
    c3, c4 = st.columns(2)
    with c3:
        st.subheader("Puissance solaire")
        st.plotly_chart(chart_line(energy, "pv_w", "PV", "Puissance (W)"),
                        use_container_width=True)
    with c4:
        st.subheader("Tension batterie")
        st.plotly_chart(chart_line(energy, "batt_v", "Batterie", "Tension (V)"),
                        use_container_width=True)

    # --- Pompe ---
    st.subheader("Pompe")
    status = status or {}
    pump = status.get("pump") or {}
    on = pump.get("pump_on")
    p = st.columns(4)
    p[0].metric("ESP32", "en ligne" if status.get("esp32_online") else "hors ligne")
    p[1].metric("Pompe", "ON" if on else ("OFF" if on is not None else "inconnu"))
    p[2].metric("Cooldown restant",
                fmt(status.get("cooldown_remaining_s"), "{:.0f}", " s"))
    p[3].metric("Broker MQTT",
                "connecté" if status.get("mqtt_connected") else "déconnecté")
    st.caption(f"Dernier état de pompe reçu : {pump.get('ts', '-')} (message du broker).")

    # --- Décisions de l'IA ---
    st.subheader("Décisions de l'IA (Fog)")
    if dec.empty:
        st.info("Aucune décision pour l'instant.")
    else:
        wanted = [c for c in ["time", "action", "rule", "reason", "soil_now",
                              "soil_pred_6h", "pv_w", "soc", "duration_s"]
                  if c in dec.columns]
        st.dataframe(show_time(dec[wanted]).head(15), hide_index=True,
                     use_container_width=True)

    # --- Commandes ---
    st.subheader("Dernières commandes de pompe")
    if cmds.empty:
        st.info("Aucune commande enregistrée.")
    else:
        st.dataframe(show_time(cmds).head(15), hide_index=True,
                     use_container_width=True)


st.title("SmartDrip-Solar : tableau de bord")
live()