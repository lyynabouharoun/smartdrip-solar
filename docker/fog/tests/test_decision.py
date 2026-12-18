"""Tests de la logique de décision énergétique.

Lancement (depuis docker/fog) :  python -m pytest -v tests
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from decision import (  # noqa: E402
    MAX_DURATION_S,
    MIN_DURATION_S,
    DecisionInput,
    decide,
    irrigation_duration,
    soc_from_voltage,
)


def make(**kw):
    """Situation de base : sol correct, plein soleil, batterie pleine, midi."""
    base = dict(soil_now=0.50, soil_pred=0.48, pv_w=15.0, soc=90.0, hour=12)
    base.update(kw)
    return DecisionInput(**base)


# ----- Scénarios demandés dans la fiche de tâche -----

def test_sol_sec_batterie_pleine_arrose():
    d = decide(make(soil_now=0.20, soil_pred=0.15, pv_w=2.0, soc=95.0))
    assert d.action == "pump_on" and d.rule == "R6"
    assert MIN_DURATION_S <= d.duration_s <= MAX_DURATION_S


def test_sol_sec_batterie_faible_jour_nuageux_reporte():
    d = decide(make(soil_now=0.25, soil_pred=0.20, pv_w=3.0, soc=35.0, hour=9))
    assert d.action == "none" and d.rule == "R8"


def test_sol_sec_batterie_faible_plein_soleil_arrose():
    d = decide(make(soil_now=0.25, soil_pred=0.20, pv_w=16.0, soc=35.0, hour=13))
    assert d.action == "pump_on" and d.rule == "R6"


def test_nuit_batterie_faible_reporte_au_matin():
    d = decide(make(soil_now=0.25, soil_pred=0.22, pv_w=0.0, soc=40.0, hour=22))
    assert d.action == "none" and d.rule == "R9"


def test_nuit_batterie_pleine_arrose():
    d = decide(make(soil_now=0.25, soil_pred=0.22, pv_w=0.0, soc=85.0, hour=22))
    assert d.action == "pump_on" and d.rule == "R6"


def test_pluie_prevue_reporte():
    d = decide(make(soil_now=0.25, soil_pred=0.20, rain_expected=True))
    assert d.action == "none" and d.rule == "R5"


def test_pluie_prevue_mais_sol_critique_arrose():
    d = decide(make(soil_now=0.10, soil_pred=0.08, rain_expected=True))
    assert d.action == "pump_on"


# ----- Sécurité énergie -----

def test_soc_critique_arret_force():
    d = decide(make(soil_now=0.10, soc=15.0, pump_on=True))
    assert d.action == "pump_off" and d.rule == "R1"


def test_soc_critique_pas_d_arrosage_meme_sol_tres_sec():
    d = decide(make(soil_now=0.05, soil_pred=0.03, soc=19.9, pv_w=20.0))
    assert d.action == "none" and d.rule == "R1"


def test_sol_critique_batterie_basse_arrosage_reduit():
    d = decide(make(soil_now=0.10, soil_pred=0.08, pv_w=1.0, soc=30.0, hour=21))
    full = irrigation_duration(0.10, 0.08)
    assert d.action == "pump_on" and d.rule == "R7"
    assert d.duration_s < full


# ----- Apport de la prédiction IA -----

def test_anticipation_sol_correct_mais_sec_dans_6h():
    d = decide(make(soil_now=0.35, soil_pred=0.25))
    assert d.action == "pump_on" and d.rule == "R6"


def test_pas_de_besoin():
    d = decide(make(soil_now=0.45, soil_pred=0.40))
    assert d.action == "none" and d.rule == "R3"


def test_sans_modele_on_utilise_l_humidite_actuelle():
    assert decide(make(soil_now=0.25, soil_pred=None)).action == "pump_on"
    assert decide(make(soil_now=0.45, soil_pred=None)).action == "none"


# ----- Pompe, cooldown, entrées -----

def test_pompe_en_marche_sol_humide_arret():
    d = decide(make(soil_now=0.75, pump_on=True))
    assert d.action == "pump_off" and d.rule == "R2"


def test_pompe_en_marche_sol_pas_encore_humide_rien():
    d = decide(make(soil_now=0.40, pump_on=True))
    assert d.action == "none" and d.rule == "R2"


def test_cooldown_bloque():
    d = decide(make(soil_now=0.20, cooldown_remaining_s=60))
    assert d.action == "none" and d.rule == "R4"


@pytest.mark.parametrize("bad", [
    dict(soil_now=1.5), dict(soil_pred=-0.1), dict(soc=120.0), dict(hour=25), dict(pv_w=-1.0),
])
def test_entrees_invalides(bad):
    assert decide(make(**bad)).rule == "R0"


# ----- Durée et SoC -----

def test_duree_proportionnelle_et_bornee():
    assert irrigation_duration(0.54, None) == MIN_DURATION_S
    assert irrigation_duration(0.00, None) == MAX_DURATION_S
    assert irrigation_duration(0.45, None) < irrigation_duration(0.35, None)
    assert irrigation_duration(0.40, 0.30) == 50  # déficit 25 points x 2 s


def test_soc_depuis_tension():
    assert soc_from_voltage(12.9) == 100
    assert soc_from_voltage(10.0) == 0
    assert soc_from_voltage(12.10) == pytest.approx(50)
    assert 70 < soc_from_voltage(12.4) < 80   # valeur simulée par l'ESP32
