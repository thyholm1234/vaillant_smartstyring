"""Lav NIBE-udgaven af dashboardet ud fra dashboard/varmepumpe.json.

    python3 tools/nibe_dashboard.py dashboard/varmepumpe.json <entiteter.txt> <hydraulik.json> <ud.json> [--bubble] [--mushroom]

* ebusd-entiteter oversættes til NIBE (myUplink) hvor der findes et modstykke.
* Kort der stadig peger på noget, anlægget ikke har, fjernes (i entities-kort kun den enkelte række).
* Visningerne 'vrc700' og 'raadata' erstattes af NIBE-visninger.
* Hydraulik-kortet (uændret) lægges øverst i Oversigt.

<entiteter.txt> er de entity_id'er, der findes på målinstansen efter migrering (ét pr. linje).
"""
from __future__ import annotations

import copy
import json
import re
import sys

D, E = "udenfor_vvm_310_3x400v", "vvm_310_3x400v"
EB = "heating_ebusd"

MAP = {
    f"binary_sensor.{EB}_global_signal": f"binary_sensor.{D}_forbindelse",
    f"sensor.{EB}_700_displayedoutsidetemp": f"sensor.{D}_outdoor_temperature",
    f"sensor.{EB}_700_hc1actualflowtempdesired": f"sensor.{D}_calculated_supply_climate_system_1",
    f"sensor.{EB}_700_hwcstoragetemp": f"sensor.{D}_hot_water_top_bt7",
    f"sensor.{EB}_700_hwctempdesired": f"number.{D}_stop_temp_normal",
    f"sensor.{EB}_hmu_currentconsumedpower": f"sensor.{E}_el_current_power_consumption",
    f"sensor.{EB}_hmu_energyintegral": f"sensor.{D}_degree_minutes",
    f"sensor.{EB}_hmu_flowtemp": f"sensor.{D}_supply_line_eb101_bt12",
    f"sensor.{EB}_hmu_status01_temp_1": f"sensor.{D}_return_line_eb101_bt3",
    f"sensor.{EB}_hmu_rundataairinlettemp": f"sensor.{D}_outd_temperature_eb101_bt28",
    f"sensor.{EB}_hmu_rundatacompressorspeed": f"sensor.{D}_current_compressor_frequency_eb101",
    f"sensor.{EB}_hmu_rundatacompressoroutlettemp": f"sensor.{D}_discharge_eb101_bt14",
    f"sensor.{EB}_hmu_rundatacompressorinlettemp": f"sensor.{D}_suction_gas_eb101_bt17",
    f"sensor.{EB}_hmu_rundatahighpressure": f"sensor.{D}_high_pressure_eb101_bp9",
    f"sensor.{EB}_hmu_rundataeevpositionabs": f"sensor.{D}_eev_position_eb101",
    f"sensor.{EB}_hmu_rundatafan1speed": f"sensor.{D}_fan_speed_eb101",
    f"sensor.{EB}_hmu_rundatastatuscode": "sensor.vp_driftsstatus",
    f"sensor.{EB}_hmu_runstatscompressorhours": f"sensor.{D}_total_operating_time",
    f"sensor.{EB}_hmu_runstatscompressorstarts": f"sensor.{D}_number_of_starts",
    f"sensor.{EB}_hmu_runstatshwchours": f"sensor.{D}_of_which_hot_water_2",
    f"sensor.{EB}_hmu_totalenergyusage": f"sensor.{E}_10_years_consumption",
    f"sensor.{EB}_hmu_status01_pumpstate": f"binary_sensor.{D}_pump_heating_medium_gp6",
    "select.vp_global_driftsform": "input_select.vp_global_driftsform",
    "select.vp_vand_driftsform": "input_select.vp_vand_driftsform",
    "weather.gudrunsvej_3h_st_8": "weather.forecast_hjem",
}
# læses med standardværdi i kortenes JavaScript: må gerne mangle
OPTIONAL = {"input_text.vp_fjernvarmevaerk", "sensor.varmemodel_balancetemperatur"}
TEXT = [("Mål til VRC700", "Mål til NIBE"), ("VRC700", "NIBE"), ("eBUS", "myUplink")]
ENT_RE = re.compile(r"\b(?:sensor|binary_sensor|switch|number|select|button|text|time|datetime|input_boolean|"
                    r"input_number|input_select|input_text|input_datetime|script|automation|weather|climate)"
                    r"\.[a-z0-9_]+")


def remap(obj):
    s = json.dumps(obj, ensure_ascii=False)
    for a, b in MAP.items():
        s = re.sub(re.escape(a) + r"(?![a-z0-9_])", b, s)
    for a, b in TEXT:
        s = s.replace(a, b)
    return json.loads(s)


def missing(obj, have: set[str]) -> set[str]:
    return {e for e in ENT_RE.findall(json.dumps(obj, ensure_ascii=False)) if e not in have and e not in OPTIONAL}


def clean_card(card: dict, have: set[str]) -> dict | None:
    t = card.get("type", "")
    if t in ("vertical-stack", "horizontal-stack", "grid"):
        kids = [k for k in (clean_card(c, have) for c in card.get("cards", [])) if k]
        if not kids:
            return None
        card = {**card, "cards": kids}
    elif t == "conditional":
        inner = clean_card(card.get("card", {}), have)
        if inner is None:
            return None
        card = {**card, "card": inner}
        conds = [c for c in card.get("conditions", []) if not missing(c, have)]
        card["conditions"] = conds
    elif t in ("entities", "glance") and "entities" in card:
        rows = [r for r in card["entities"] if not missing(r, have)]
        if not [r for r in rows if not (isinstance(r, dict) and r.get("type") in ("section", "divider"))]:
            return None
        card = {**card, "entities": rows}
    elif t == "custom:apexcharts-card" and "series" in card:
        series = [x for x in card["series"] if not missing(x, have)]
        if not series:
            return None
        card = {**card, "series": series}
    if t == "custom:bubble-card":
        kids = [k for k in (clean_card(c, have) for c in card.get("cards", [])) if k]
        return {**card, "cards": kids} if not missing({k: v for k, v in card.items() if k != "cards"}, have) else None
    if missing(card, have):
        return None
    return card


def clean_section(sec: dict, have: set[str]) -> dict | None:
    cards = [c for c in (clean_card(c, have) for c in sec.get("cards", [])) if c]
    out = []                       # overskrifter uden kort under sig fjernes
    for i, c in enumerate(cards):
        if c.get("type") == "heading" and (i + 1 == len(cards) or cards[i + 1].get("type") == "heading"):
            continue
        out.append(c)
    return {**sec, "cards": out} if [c for c in out if c.get("type") != "heading"] else None


def nibe_views() -> list[dict]:
    hd = lambda t: {"type": "heading", "heading": t}  # noqa: E731
    return [{
        "title": "NIBE", "path": "nibe", "icon": "mdi:heat-pump", "type": "sections", "max_columns": 4,
        "sections": [
            {"type": "grid", "cards": [hd("Rum: °C → varmeforskydning"), {
                "type": "entities", "entities": [
                    "number.vp_rum_dag_basis", "number.vp_rum_nat_basis", "number.vp_basis_forskydning",
                    "number.vp_k_pr_trin", "sensor.vp_mal_forskydning", f"number.{D}_offset",
                    "switch.vp_natsaenkning", "binary_sensor.vp_dagperiode"]},
                {"type": "markdown", "content": (
                    "Integrationen regner i rumtemperatur. NIBE får **varmeforskydning = basisforskydning + "
                    "(mål − dagbasis) / K pr. trin**, rundet til hele trin. Radiatorer: typisk 2–3 trin pr. grad "
                    "(0,3–0,5 K pr. trin), gulvvarme ca. 1 trin pr. grad. Er det for koldt/varmt ved basis, så ret "
                    "basisforskydningen – ikke dagbasis.\n\nNår smart prisstyring er slukket, skrives intet til "
                    "NIBE, og ændringer i myUplink-appen bliver nye basisværdier.")}]},
            {"type": "grid", "cards": [hd("Ugeplan (dag/nat)"), {
                "type": "entities", "entities": [f"text.vp_uge_{d}" for d in
                                                 ("mandag", "tirsdag", "onsdag", "torsdag", "fredag", "lordag",
                                                  "sondag")]},
                {"type": "markdown", "content": "Fx `05:30-22:00` eller `06:00-09:00, 16:00-23:00`. Bruges kun når "
                                                "**VP natsænkning** er slået til; ellers er det dag hele døgnet."}]},
            {"type": "grid", "cards": [hd("Varmt vand (Normal)"), {
                "type": "entities", "entities": [
                    "number.vp_varmt_vand_basis", "number.vp_vand_hysterese", f"number.{D}_stop_temp_normal",
                    f"number.{D}_start_temp_normal", f"select.{D}_hot_water_demand", f"select.{D}_hot_water_boost",
                    f"sensor.{D}_hot_water_top_bt7", f"sensor.{D}_hot_water_charging_bt6"]}]},
            {"type": "grid", "cards": [hd("NIBE lige nu"), {
                "type": "entities", "entities": [
                    "sensor.vp_driftsstatus", f"select.{D}_op_mode", f"sensor.{D}_degree_minutes",
                    f"sensor.{D}_heating_curve", f"sensor.{D}_calculated_supply_climate_system_1",
                    f"sensor.{D}_supply_line_bt2", f"sensor.{D}_current_compressor_frequency_eb101",
                    f"sensor.{D}_power_internal_add_heat", f"binary_sensor.{D}_alarm", "number.vp_veto_temp",
                    "number.vp_veto_timer"]}]},
        ]}, {
        "title": "Rådata", "path": "raadata", "icon": "mdi:database", "type": "sections", "max_columns": 4,
        "sections": [{"type": "grid", "column_span": 4, "cards": [hd("NIBE (myUplink)"), {
            "type": "entity-filter", "state_filter": [{"operator": "not in", "value": ["unavailable"]}],
            "entities": [], "card": {"type": "entities"},
            "_filter_prefix": [f"sensor.{D}_", f"sensor.{E}_", f"binary_sensor.{D}_"]}]}]}]


BUBBLE = "--bubble" in sys.argv       # Bubble Card installeret på målet: behold fravær-popuppen
MUSHROOM = "--mushroom" in sys.argv   # Mushroom installeret på målet: behold chips


def native(card: dict) -> list[dict]:
    """Ingen HACS-kort på målet: mushroom-chips → markdown-linje, bubble-card pop-up → almindelige kort."""
    t = card.get("type")
    if t == "custom:mushroom-chips-card" and not MUSHROOM:
        parts = []
        for ch in card.get("chips", []):
            icon = ch.get("icon", "")
            parts.append((f'<ha-icon icon="{icon}"></ha-icon> ' if icon else "") + ch.get("content", ""))
        return [{"type": "markdown", "text_only": True,
                 "content": "<center>" + " &nbsp;·&nbsp; ".join(parts) + "</center>"}]
    if t == "custom:bubble-card" and card.get("card_type") == "pop-up" and not BUBBLE:
        return [{"type": "heading", "heading": card.get("name", ""), "icon": card.get("icon")}] + card.get("cards", [])
    return [card]


def build(src: dict, have: set[str], hydraulic: dict) -> dict:
    out = copy.deepcopy(src)
    views = []
    for v in out["views"]:
        if v.get("path") in ("vrc700", "raadata"):
            continue
        v = remap(v)
        secs = [s for s in (clean_section(s, have) for s in v.get("sections", [])) if s]
        for sec in secs:
            sec["cards"] = [n for c in sec["cards"] for n in native(c)]
        if v.get("path") == "oversigt" and BUBBLE:     # popuppen åbnes fra en flise (kortet røres ikke)
            for sec in secs:
                if sec["cards"] and sec["cards"][0].get("type") in ("markdown", "custom:mushroom-chips-card"):
                    sec["cards"].append({"type": "tile", "entity": "sensor.vp_fravaer_status", "name": "Fravær",
                                         "icon": "mdi:bag-suitcase", "vertical": False,
                                         "tap_action": {"action": "navigate", "navigation_path": "#fravaer"},
                                         "icon_tap_action": {"action": "navigate", "navigation_path": "#fravaer"}})
                    break
        if v.get("path") == "oversigt":
            secs.insert(0, {"type": "grid", "column_span": 2, "cards": [hydraulic]})
        v["sections"] = secs
        views.append(v)
    nv = nibe_views()
    for card_sec in nv[1]["sections"]:
        flt = card_sec["cards"][1]
        prefixes = flt.pop("_filter_prefix")
        flt["entities"] = sorted(e for e in have if e.startswith(tuple(prefixes)))
    views[-1:-1] = []
    views.extend(nv)
    out["views"] = views
    return out


if __name__ == "__main__":
    sys.argv = [a for a in sys.argv if a not in ("--bubble", "--mushroom")]
    src = json.load(open(sys.argv[1]))
    have = {ln.strip() for ln in open(sys.argv[2]) if ln.strip()}
    hyd = json.load(open(sys.argv[3]))
    res = build(src, have, hyd)
    json.dump(res, open(sys.argv[4], "w"), ensure_ascii=False, indent=1)
    left = missing(res, have)
    print("views:", [v.get("path") for v in res["views"]], "mangler:", sorted(left))
