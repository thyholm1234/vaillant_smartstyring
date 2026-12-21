"""NIBE (myUplink) som anlæg: entitetskort og rene hjælpefunktioner.

Integrationen regner i rumtemperatur (°C). NIBE uden rumføler styres med varmeforskydning
(hele trin, -10..10), så rummål omregnes: trin = basisforskydning + (mål − basis) / (K pr. trin).
Varmt vand styres med stop-/starttemperatur for niveau Normal (start = stop − hysterese) og
opladning med NIBEs engangshævning (select hot_water_boost, valg nr. 2).
"""
from __future__ import annotations

from datetime import datetime

# rå nøgle → (domæne, præfiks-type, suffiks). 'd' = enhedens præfiks (fx udenfor_vvm_310_3x400v),
# 'e' = energimålerens præfiks (fx vvm_310_3x400v). Nøglerne svarer til const.RAW, hvor det giver mening.
ENT: dict[str, tuple[str, str, str]] = {
    "power": ("sensor", "e", "el_current_power_consumption"),
    "heatcap": ("sensor", "d", "heat_capacity_eb101"),
    "freq": ("sensor", "d", "current_compressor_frequency_eb101"),
    "priority": ("sensor", "d", "priority"),
    "defrost": ("sensor", "d", "defrosting_eb101_ep14"),
    "flowtemp": ("sensor", "d", "supply_line_eb101_bt12"),
    "ret": ("sensor", "d", "return_line_eb101_bt3"),
    "systemflow": ("sensor", "d", "supply_line_bt2"),
    "hc1_desired": ("sensor", "d", "calculated_supply_climate_system_1"),
    "airinlet": ("sensor", "d", "outd_temperature_eb101_bt28"),
    "outside": ("sensor", "d", "outdoor_temperature"),
    "storage": ("sensor", "d", "hot_water_top_bt7"),
    "storage_low": ("sensor", "d", "hot_water_charging_bt6"),
    "starts": ("sensor", "d", "number_of_starts"),
    "comp_hours": ("sensor", "d", "total_operating_time"),
    "hwchours": ("sensor", "d", "of_which_hot_water_2"),
    "energyintegral": ("sensor", "d", "degree_minutes"),
    "curve": ("sensor", "d", "heating_curve"),
    "addheat": ("sensor", "d", "power_internal_add_heat"),
    "totalenergy": ("sensor", "e", "10_years_consumption"),
    "cons1y": ("sensor", "e", "1_years_consumption"),
    "prod1y": ("sensor", "e", "1_years_production"),
    "cons10y": ("sensor", "e", "10_years_consumption"),
    "prod10y": ("sensor", "e", "10_years_production"),
    "el_hc_h": ("sensor", "e", "el_energy_used_for_heating_current_hour"),
    "el_hw_h": ("sensor", "e", "el_energy_used_for_hot_water_current_hour"),
    "el_add_hc_h": ("sensor", "e", "el_energy_used_by_additional_heater_for_heating_current_hour"),
    "el_add_hw_h": ("sensor", "e", "el_energy_used_by_additional_heater_for_hot_water_current_hour"),
    "heat_hc_h": ("sensor", "e", "el_energy_produced_for_heating_current_hour"),
    "heat_hw_h": ("sensor", "e", "el_energy_produced_for_hot_water_current_hour"),
    "bt53": ("sensor", "d", "solar_panels_bt53"),
    "bt54": ("sensor", "d", "solar_tank_bottom_bt54"),
    "solar_cooling": ("sensor", "d", "solar_panel_cooling"),
    "sol_stop_dt": ("sensor", "d", "stop_delta_t"),
    "sol_start_dt": ("number", "d", "start_delta_t"),
    "max_collector": ("number", "d", "max_solar_collector_temp"),
    "max_tank": ("number", "d", "max_tank_temperature"),
    # skrivbare
    "offset": ("number", "d", "offset"),
    "stop_normal": ("number", "d", "stop_temp_normal"),
    "start_normal": ("number", "d", "start_temp_normal"),
    "demand": ("select", "d", "hot_water_demand"),
    "boost": ("select", "d", "hot_water_boost"),
    "connected": ("binary_sensor", "d", "forbindelse"),
}
# tilsvarende const.RAW-nøgler (så resten af koordinatoren kan bruge samme navne)
ALIASES = {"hwcdesired": "stop_normal"}

STOP_MIN, STOP_MAX, START_MIN, START_MAX = 35, 60, 5, 55
HWC_OFF = (25, 20)          # (stop, start) under fravær: brugsvandet er reelt slukket
OFFSET_MIN, OFFSET_MAX = -10, 10
SOLAR_START_DT, SOLAR_STOP_DT = 8.0, 4.0

PRIO_TEXT = {10: "Standby", 20: "Varmt vand", 30: "Opvarmning", 40: "Pool", 60: "Køling"}


def entity_ids(dev_prefix: str, energy_prefix: str) -> dict[str, str]:
    out = {k: f"{dom}.{dev_prefix if kind == 'd' else energy_prefix}_{sfx}" for k, (dom, kind, sfx) in ENT.items()}
    for a, k in ALIASES.items():
        out[a] = out[k]
    return out


def f(v, d=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def to_offset(target: float, base: float, base_offset: float, k_per_step: float) -> int:
    """Rummål (°C) → varmeforskydning (hele trin), klemt til NIBEs område."""
    k = k_per_step if k_per_step and k_per_step > 0 else 1.0
    return int(min(max(round(base_offset + (target - base) / k), OFFSET_MIN), OFFSET_MAX))


def from_offset(offset: float, base: float, base_offset: float, k_per_step: float) -> float:
    """Varmeforskydning → det rummål (°C), den svarer til."""
    return base + (offset - base_offset) * (k_per_step or 1.0)


def water_setpoints(target: float, hysteresis: float) -> tuple[int, int]:
    """(stop, start) for niveau Normal ud fra måltemperaturen."""
    stop = int(min(max(round(target), STOP_MIN), STOP_MAX))
    start = int(min(max(round(stop - hysteresis), START_MIN), min(START_MAX, stop - 1)))
    return stop, start


def status(x: dict) -> str:
    """Status i samme sprog som Vaillants RunDataStatusCode (heat_…, hwc_…, deicing_active, …)."""
    if not x.get("connected"):
        return ""
    run = (f(x.get("freq"), 0) or 0) > 0
    el = (f(x.get("addheat"), 0) or 0) > 0
    pr = int(f(x.get("priority"), 0) or 0)
    if (f(x.get("defrost"), 0) or 0) > 0:
        return "deicing_active"
    base = {20: "hwc", 30: "heat", 40: "heat", 60: "cooling"}.get(pr)
    if base is None:
        return "standby" + ("_immersion_heater_active" if el else "")
    what = ("compressor_and_immersion_heater_active" if run and el else
            "immersion_heater_active" if el else "compressor_active" if run else "compressor_blocked")
    return f"{base}_{what}"


def card_state(x: dict) -> str:
    """Normaliseret tilstand til heatpump-hydraulic-card: off, defrost, dhw, heating, cooling, idle."""
    if not x.get("connected"):
        return "off"
    if (f(x.get("defrost"), 0) or 0) > 0:
        return "defrost"
    pr = int(f(x.get("priority"), 0) or 0)
    return {20: "dhw", 30: "heating", 40: "heating", 60: "cooling"}.get(pr, "idle")


def operation_text(x: dict) -> str:
    if not x.get("connected"):
        return "Ingen forbindelse"
    if (f(x.get("defrost"), 0) or 0) > 0:
        return "Afrimning"
    pr = int(f(x.get("priority"), 0) or 0)
    el = f(x.get("addheat"), 0) or 0
    t = PRIO_TEXT.get(pr, f"Ukendt ({pr})")
    return t + (f" + elpatron {round(el, 1):g} kW" if el > 0 else "")


def boost_active(state: str | None, options: list | None) -> bool:
    return bool(options) and state not in (None, "", "unknown", "unavailable") and state != options[0]


def hour_sum(*vals) -> float | None:
    nums = [f(v) for v in vals if f(v) is not None]
    return round(sum(nums), 3) if nums else None


def solar_active(prev: bool, dt: float | None, collector: float | None, tank: float | None,
                 start: float, stop: float, max_collector: float, max_tank: float) -> bool:
    """Solpumpen kører (skøn): starter ved ΔT ≥ start, stopper ved ΔT ≤ stop; stop ved overtemperatur."""
    if dt is None or collector is None or tank is None:
        return False
    if collector >= max_collector or tank >= max_tank:
        return False
    return dt > stop if prev else dt >= start


def solar_text(active: bool, dt: float | None, collector: float | None, tank: float | None, start: float,
               max_collector: float, max_tank: float, cooling: bool) -> str:
    if dt is None:
        return "Ingen data"
    if cooling:
        return "Solfangerkøling aktiv"
    if collector is not None and collector >= max_collector:
        return "Stop – solfanger for varm"
    if tank is not None and tank >= max_tank:
        return "Stop – solartank for varm"
    if active:
        return f"Samler varme (ΔT {dt:g} K)"
    return f"Venter – for lille ΔT ({dt:g} K, starter ved {int(start)} K)"


def in_schedule(text: str, now: datetime) -> bool:
    """Er klokken inden for en periode i ugeplanen (fx '05:30-22:00, 23:00-24:00')?"""
    t = (text or "").replace(" ", "").replace(".", ":").replace("–", "-")
    m = now.hour * 60 + now.minute
    for part in t.split(","):
        if "-" not in part:
            continue
        a, b = part.split("-", 1)
        try:
            fm = int(a.split(":")[0]) * 60 + int(a.split(":")[1])
            tm = int(b.split(":")[0]) * 60 + int(b.split(":")[1])
        except (ValueError, IndexError):
            continue
        tm = 1440 if tm == 0 else tm
        if fm <= m < tm:
            return True
    return False
