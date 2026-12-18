"""
SmartDrip-Solar - Logique de décision énergétique (J3, Mbr 1)
=============================================================

Ce module décide QUAND irriguer et COMBIEN DE TEMPS, en combinant :
  - l'humidité du sol actuelle et l'humidité PRÉDITE (modèle IA de Mbr 2, H+6),
  - l'énergie disponible : puissance solaire (pv_w) et batterie (SoC),
  - l'état de la pompe, le cooldown et une éventuelle pluie prévue.

Il est INDÉPENDANT du modèle IA et de MQTT : entrée = un DecisionInput,
sortie = une Decision (action pump_on / pump_off / none + durée + règle).
Il n'utilise que la bibliothèque standard, donc il se teste avec pytest
sans broker ni Docker.

Les règles sont évaluées DANS L'ORDRE ; la première qui s'applique décide
(voir RULES_TABLE en bas du fichier et REGLES_DECISION.md pour le rapport).
"""

from dataclasses import dataclass
from typing import Optional

# ---------------------------------------------------------------------------
# Paramètres (modifiables ici ; valeurs de simulation, à recalibrer sur le
# matériel réel : débit des goutteurs, capacité de la batterie, panneau)
# ---------------------------------------------------------------------------
DRY_THRESHOLD = 0.30        # sous ce seuil, le sol a besoin d'eau
WET_THRESHOLD = 0.70        # au-dessus, on arrête la pompe
TARGET_MOISTURE = 0.55      # humidité visée après l'arrosage
CRITICAL_MOISTURE = 0.15    # sol très sec : arrosage court même si énergie juste

SOC_CRITICAL = 20.0         # % : arrêt forcé, aucune irrigation
SOC_LOW = 50.0              # % : sous ce niveau, on attend le soleil
PV_MIN_W = 10.0             # W : assez de soleil pour alimenter la pompe
                            #     (pompe simulée 12 V x 0,7 A = 8,4 W)

SECONDS_PER_POINT = 2.0     # 2 s d'arrosage par point d'humidité manquant
MIN_DURATION_S = 10         # en dessous, l'arrosage ne sert à rien
MAX_DURATION_S = 60         # plafond (le firmware coupe de toute façon à MAX_RUN_S)
LOW_ENERGY_FACTOR = 0.5     # arrosage d'urgence sur batterie basse : durée / 2

DAY_START_H = 7             # heures de fort ensoleillement (heure locale)
DAY_END_H = 17

# 12 V plomb-acide au repos : tension -> état de charge (%)
# (approximation ; utilisée si l'ESP32 n'envoie que batt_v)
_BATT_TABLE = [
    (10.50, 0), (11.51, 10), (11.66, 20), (11.81, 30), (11.96, 40),
    (12.10, 50), (12.24, 60), (12.37, 70), (12.50, 80), (12.62, 90),
    (12.73, 100),
]


def soc_from_voltage(batt_v: float) -> float:
    """Estime l'état de charge (0-100 %) d'une batterie 12 V à partir de sa tension."""
    if batt_v <= _BATT_TABLE[0][0]:
        return 0.0
    if batt_v >= _BATT_TABLE[-1][0]:
        return 100.0
    for (v0, s0), (v1, s1) in zip(_BATT_TABLE, _BATT_TABLE[1:]):
        if v0 <= batt_v <= v1:
            return s0 + (s1 - s0) * (batt_v - v0) / (v1 - v0)
    return 0.0  # inaccessible


@dataclass
class DecisionInput:
    soil_now: float                      # humidité actuelle (0..1)
    soil_pred: Optional[float]           # humidité prédite à H+6 (0..1) ; None = pas de modèle
    pv_w: float                          # puissance solaire instantanée (W)
    soc: float                           # état de charge batterie (%)
    hour: int                            # heure locale (0..23)
    pump_on: bool = False
    cooldown_remaining_s: float = 0.0
    rain_expected: bool = False          # pluie prévue (météo), False si inconnu


@dataclass
class Decision:
    action: str                          # "pump_on", "pump_off" ou "none"
    duration_s: int                      # durée demandée (0 si pas pump_on)
    rule: str                            # identifiant de la règle (R0..R9)
    reason: str                          # explication lisible (journaux, base, rapport)


def irrigation_duration(soil_now: float, soil_pred: Optional[float]) -> int:
    """Durée proportionnelle au déficit d'humidité, bornée entre MIN et MAX."""
    worst = soil_now if soil_pred is None else min(soil_now, soil_pred)
    deficit_points = max(0.0, TARGET_MOISTURE - worst) * 100
    seconds = round(deficit_points * SECONDS_PER_POINT)
    return int(min(MAX_DURATION_S, max(MIN_DURATION_S, seconds)))


def _valid(x: DecisionInput) -> bool:
    ok = 0.0 <= x.soil_now <= 1.0 and 0.0 <= x.soc <= 100.0 and 0 <= x.hour <= 23
    ok = ok and x.pv_w >= 0.0
    if x.soil_pred is not None:
        ok = ok and 0.0 <= x.soil_pred <= 1.0
    return ok


def decide(x: DecisionInput) -> Decision:
    """Applique les règles dans l'ordre et renvoie la décision."""
    # R0 : données incohérentes -> on ne touche à rien
    if not _valid(x):
        return Decision("none", 0, "R0", "données invalides, aucune action")

    # R1 : batterie critique -> arrêt forcé
    if x.soc < SOC_CRITICAL:
        if x.pump_on:
            return Decision("pump_off", 0, "R1",
                            f"SoC critique ({x.soc:.0f} %) : arrêt forcé de la pompe")
        return Decision("none", 0, "R1",
                        f"SoC critique ({x.soc:.0f} %) : irrigation interdite")

    # R2 : pompe en marche et sol humide -> arrêt
    if x.pump_on:
        if x.soil_now >= WET_THRESHOLD:
            return Decision("pump_off", 0, "R2",
                            f"sol humide ({x.soil_now:.2f}) : arrêt de la pompe")
        return Decision("none", 0, "R2", "pompe déjà en marche, le timer ESP32 la coupera")

    pred = x.soil_now if x.soil_pred is None else x.soil_pred
    needs_water = x.soil_now < DRY_THRESHOLD or pred < DRY_THRESHOLD
    critical = x.soil_now < CRITICAL_MOISTURE

    # R3 : pas besoin d'eau, ni maintenant ni dans 6 h
    if not needs_water:
        return Decision("none", 0, "R3",
                        f"pas de besoin (actuel {x.soil_now:.2f}, prédit {pred:.2f})")

    # R4 : cooldown actif
    if x.cooldown_remaining_s > 0:
        return Decision("none", 0, "R4",
                        f"cooldown actif ({x.cooldown_remaining_s:.0f} s restantes)")

    # R5 : pluie prévue -> on reporte, sauf sol critique
    if x.rain_expected and not critical:
        return Decision("none", 0, "R5", "pluie prévue : arrosage reporté")

    duration = irrigation_duration(x.soil_now, x.soil_pred)
    sunny = x.pv_w >= PV_MIN_W
    daytime = DAY_START_H <= x.hour < DAY_END_H
    why = "sol sec" if x.soil_now < DRY_THRESHOLD else f"sec prévu à H+6 ({pred:.2f})"

    # R6 : énergie suffisante (soleil OU batterie confortable) -> on arrose
    if sunny or x.soc >= SOC_LOW:
        source = "solaire" if sunny else f"batterie {x.soc:.0f} %"
        return Decision("pump_on", duration, "R6",
                        f"{why}, énergie suffisante ({source}) : {duration} s")

    # Ici : batterie basse (20-50 %) et peu de soleil.
    # R7 : sol critique -> arrosage court d'urgence
    if critical:
        short = max(MIN_DURATION_S, round(duration * LOW_ENERGY_FACTOR))
        return Decision("pump_on", short, "R7",
                        f"sol critique ({x.soil_now:.2f}) sur batterie basse : "
                        f"arrosage réduit {short} s")

    # R8 : la journée n'est pas finie -> attendre le soleil
    if x.hour < DAY_END_H:
        return Decision("none", 0, "R8",
                        f"{why} mais batterie basse ({x.soc:.0f} %) et peu de soleil : "
                        f"report aux heures ensoleillées")

    # R9 : soirée / nuit, batterie basse -> report au lendemain matin
    return Decision("none", 0, "R9",
                    f"{why}, nuit et batterie basse ({x.soc:.0f} %) : report au matin")


# Tableau des règles (pour le rapport et pour l'affichage)
RULES_TABLE = [
    ("R0", "Entrées hors plage", "Aucune action"),
    ("R1", f"SoC < {SOC_CRITICAL:.0f} %", "Arrêt forcé / irrigation interdite"),
    ("R2", "Pompe en marche", f"pump_off si humidité >= {WET_THRESHOLD}, sinon rien"),
    ("R3", f"Humidité actuelle et prédite >= {DRY_THRESHOLD}", "Aucune action"),
    ("R4", "Cooldown actif", "Aucune action"),
    ("R5", "Pluie prévue (sol non critique)", "Report"),
    ("R6", f"Besoin ET (PV >= {PV_MIN_W:.0f} W OU SoC >= {SOC_LOW:.0f} %)",
     "pump_on, durée selon le déficit"),
    ("R7", f"Besoin, énergie basse, humidité < {CRITICAL_MOISTURE}", "pump_on, durée / 2"),
    ("R8", f"Besoin, énergie basse, avant {DAY_END_H} h", "Report aux heures ensoleillées"),
    ("R9", f"Besoin, énergie basse, après {DAY_END_H} h", "Report au lendemain matin"),
]
