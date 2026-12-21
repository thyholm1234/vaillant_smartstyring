"""NIBE (myUplink) som anlæg: entiteter, skyggedrift, skrivning af forskydning/varmt vand, import og spejling."""
import asyncio
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.vaillant_smartstyring import metrics, nibe
from custom_components.vaillant_smartstyring.const import DEFAULTS, DOMAIN

from .test_integration import _fast, _prices

D, E = "udenfor_vvm_310_3x400v", "vvm_310_3x400v"
NIBE_DATA = {**DEFAULTS, "backend": "nibe", "poll_ebusd": False}


def _nibe(hass, **over):
    s = hass.states.async_set
    s(f"binary_sensor.{D}_forbindelse", "on")
    vals = {
        f"sensor.{E}_el_current_power_consumption": "0.8", f"sensor.{D}_heat_capacity_eb101": "4.0",
        f"sensor.{D}_current_compressor_frequency_eb101": "34", f"sensor.{D}_priority": "30",
        f"sensor.{D}_defrosting_eb101_ep14": "0", f"sensor.{D}_supply_line_eb101_bt12": "34",
        f"sensor.{D}_return_line_eb101_bt3": "30", f"sensor.{D}_outdoor_temperature": "5",
        f"sensor.{D}_outd_temperature_eb101_bt28": "4", f"sensor.{D}_hot_water_top_bt7": "49",
        f"sensor.{D}_degree_minutes": "-100", f"sensor.{D}_heating_curve": "7",
        f"sensor.{D}_number_of_starts": "18000", f"sensor.{D}_total_operating_time": "31000",
        f"sensor.{D}_of_which_hot_water_2": "1800", f"sensor.{D}_power_internal_add_heat": "0",
        f"sensor.{E}_10_years_consumption": "9269", f"sensor.{E}_10_years_production": "45249",
        f"sensor.{E}_1_years_consumption": "3525", f"sensor.{E}_1_years_production": "17974",
        f"sensor.{E}_el_energy_used_for_heating_current_hour": "0.30",
        f"sensor.{E}_el_energy_used_for_hot_water_current_hour": "0.0",
        f"sensor.{E}_el_energy_produced_for_heating_current_hour": "1.50",
        f"sensor.{E}_el_energy_produced_for_hot_water_current_hour": "0.0",
        f"sensor.{D}_solar_panels_bt53": "30", f"sensor.{D}_solar_tank_bottom_bt54": "20",
        f"sensor.{D}_stop_delta_t": "4", f"number.{D}_start_delta_t": "8",
        f"number.{D}_offset": "1", f"number.{D}_stop_temp_normal": "50", f"number.{D}_start_temp_normal": "43",
    }
    vals.update(over)
    for k, v in vals.items():
        s(k, v)
    s(f"select.{D}_hot_water_demand", "Economy", {"options": ["Economy", "Normal", "Lux"]})
    s(f"select.{D}_hot_water_boost", "Off", {"options": ["Off", "One-time in\xadcrease", "3 hr", "6 hr", "12 hr"]})


def _fake_services(hass):
    """Erstatter skrivningen til myUplink: ændrer tilstanden og noterer kaldet."""
    calls: list[tuple[str, object]] = []

    async def fake_set(self, domain, entity_id, value):
        calls.append((entity_id, value))
        st = hass.states.get(entity_id)
        hass.states.async_set(entity_id, str(float(value)) if domain == "number" else value,
                              st.attributes if st else {})
        return True

    p = patch("custom_components.vaillant_smartstyring.coordinator.VaillantCoordinator._nibe_set", fake_set)
    p.start()
    _PATCHES.append(p)
    return calls


_PATCHES: list = []


@pytest.fixture(autouse=True)
def _stop_patches():
    yield
    while _PATCHES:
        _PATCHES.pop().stop()


async def _start(hass, data=None):
    entry = MockConfigEntry(domain=DOMAIN, data=data or NIBE_DATA)
    entry.add_to_hass(hass)
    with patch("asyncio.sleep", _fast):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry, hass.data[DOMAIN][entry.entry_id]


@pytest.fixture
async def nibe_setup(hass):
    _prices(hass)
    _nibe(hass)
    calls = _fake_services(hass)
    entry, coord = await _start(hass)
    yield entry, coord, calls
    await hass.config_entries.async_unload(entry.entry_id)


# ---------------------------------------------------------------- rene funktioner
def test_offset_conversion_and_water():
    assert nibe.to_offset(21, 21, 1, 0.4) == 1
    assert nibe.to_offset(22, 21, 1, 0.4) == 4          # +1 K = 2,5 trin → 3,5 → 4 (bankers: 4)
    assert nibe.to_offset(19, 21, 1, 0.4) == -4
    assert nibe.to_offset(40, 21, 1, 0.4) == 10          # klemt
    assert nibe.from_offset(3, 21, 1, 0.5) == 22
    assert nibe.water_setpoints(50, 7) == (50, 43)
    assert nibe.water_setpoints(60, 1) == (60, 55)       # start højst 55
    assert nibe.water_setpoints(30, 7) == (35, 28)       # stop mindst 35


def test_status_and_card_state():
    base = {"connected": True, "freq": 34, "priority": 30, "defrost": 0, "addheat": 0}
    assert nibe.status(base) == "heat_compressor_active"
    assert nibe.status({**base, "priority": 20}) == "hwc_compressor_active"
    assert nibe.status({**base, "addheat": 3}) == "heat_compressor_and_immersion_heater_active"
    assert nibe.status({**base, "defrost": 1}) == "deicing_active"
    assert nibe.status({**base, "connected": False}) == ""
    assert nibe.card_state({**base, "priority": 20}) == "dhw"
    assert nibe.card_state({**base, "priority": 10}) == "idle"
    assert nibe.operation_text({**base, "addheat": 1.5}) == "Opvarmning + elpatron 1.5 kW"


def test_schedule_and_solar():
    t = datetime(2026, 12, 21, 5, 0)
    assert not nibe.in_schedule("05:30-22:00", t)
    assert nibe.in_schedule("05:30-22:00", t.replace(hour=12))
    assert nibe.in_schedule("06:00-09:00, 16:00-24:00", t.replace(hour=23))
    assert nibe.solar_active(False, 8, 30, 22, 8, 4, 125, 85)
    assert not nibe.solar_active(False, 7, 30, 23, 8, 4, 125, 85)
    assert nibe.solar_active(True, 5, 30, 25, 8, 4, 125, 85)          # hysterese
    assert not nibe.solar_active(True, 10, 126, 25, 8, 4, 125, 85)    # overtemperatur


def test_hour_counter():
    c = metrics.HourCounter()
    for ts, v in ((0, 0.1), (60, 0.3), (120, 0.3), (3600, 0.05), (3660, 0.2)):
        c.update(ts, v)
    assert round(c.total, 3) == 0.4       # 0,2 + 0,05 (ny time) + 0,15


# ---------------------------------------------------------------- integrationen
async def test_nibe_entities_keep_old_ids(hass, nibe_setup):
    _e, coord, _c = nibe_setup
    st = hass.states
    assert coord.nibe
    for eid in ("sensor.vp_kort_tilstand", "sensor.vp_mal_forskydning", "sensor.vp_el_effekt",
                "sensor.vp_varmeeffekt_nibe", "sensor.vp_scop_1_aar", "sensor.vp_scop_10_aar",
                "sensor.vp_sol_delta_t", "sensor.vp_sol_status", "sensor.vp_solvarme_timer_i_dag",
                "sensor.vp_solfanger_max_24_t", "sensor.vp_driftsstatus", "sensor.vp_el_time",
                "binary_sensor.vp_afrimning", "binary_sensor.vp_ventil_varmt_vand",
                "binary_sensor.vp_varmt_vand_engangshaevning", "binary_sensor.vp_solvarme_aktiv",
                "binary_sensor.vp_dagperiode", "binary_sensor.vp_kompressor_korer",
                "switch.vp_natsaenkning", "number.vp_k_pr_trin", "number.vp_basis_forskydning",
                "number.vp_vand_hysterese", "sensor.vp_varmeeffekt", "sensor.vp_delta_t",
                "sensor.vp_temperaturloft", "sensor.vp_cop_i_dag", "sensor.vp_elforbrug_malt"):
        assert st.get(eid) is not None, eid
    for eid in ("select.vp_rum_driftsform", "select.vp_parameter", "switch.vp_brug_vrc_rumfoeler",
                "sensor.vp_anbefalet_pumpe", "sensor.vp_el_opvarmning_i_dag_vrc"):
        assert st.get(eid) is None, eid
    assert st.get("sensor.vp_kort_tilstand").state == "heating"
    assert st.get("sensor.vp_scop_1_aar").state == "5.1"
    assert st.get("sensor.vp_sol_delta_t").state == "10.0"
    assert st.get("binary_sensor.vp_solvarme_aktiv").state == "on"
    assert float(st.get("sensor.vp_varmeeffekt").state) == 4.0
    assert float(st.get("sensor.vp_delta_t").state) == 4.0
    assert coord.p["basis_forskydning"] == 1.0                    # hentet fra NIBE
    assert coord.p["varmt_vand_basis"] == 50.0


async def test_shadow_mode_writes_nothing_and_mirrors_basis(hass, nibe_setup):
    _e, coord, calls = nibe_setup
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.vp_smart_prisstyring"}, blocking=True)
    await hass.async_block_till_done()
    calls.clear()
    await coord.async_refresh()
    assert calls == []                                                 # skyggedrift: intet skrives
    hass.states.async_set(f"number.{D}_offset", "3")                  # ændret i myUplink-appen
    coord._state_since = dt_util.utcnow() - timedelta(minutes=5)
    coord._nibe_active = False                                         # tilbageskrivning er sket
    coord._sent = {k: (v, t - 900) for k, (v, t) in coord._sent.items()}
    await coord.async_refresh()
    assert coord.p["basis_forskydning"] == 3.0
    assert calls == []


async def test_control_writes_offset_and_water(hass, nibe_setup):
    _e, coord, calls = nibe_setup
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.vp_smart_prisstyring"}, blocking=True)
    await hass.async_block_till_done()
    coord.sw["mpc_planlaegning"] = False
    coord.p["indkoering_dage"] = 0
    coord._state, coord._state_since = None, dt_util.utcnow() - timedelta(hours=2)
    coord._slew = {}
    calls.clear()
    with patch("asyncio.sleep", _fast):
        await coord.async_refresh()
        await hass.async_block_till_done()
    data = coord.data
    assert data["state"] == "billig"
    want = nibe.to_offset(data["target_day"], coord.p["rum_dag_basis"], 1, coord.p["k_pr_trin"])
    assert want > 1
    assert hass.states.get(f"number.{D}_offset").state == str(float(want))
    assert hass.states.get("sensor.vp_mal_forskydning").state == str(want)
    stop = float(hass.states.get(f"number.{D}_stop_temp_normal").state)
    start = float(hass.states.get(f"number.{D}_start_temp_normal").state)
    assert stop == min(60, round(data["target_water"])) and stop - start == coord.p["vand_hysterese"]
    assert hass.states.get(f"select.{D}_hot_water_demand").state == "Normal"
    # slukket igen: basis skrives én gang
    calls.clear()
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.vp_smart_prisstyring"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(f"number.{D}_offset").state == "1.0"
    assert hass.states.get(f"number.{D}_stop_temp_normal").state == "50.0"


async def test_away_turns_hot_water_off(hass, nibe_setup):
    _e, coord, _calls = nibe_setup
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.vp_ude"}, blocking=True)
    await hass.async_block_till_done()
    assert coord.away["active"] and coord.away["hwc_off"]
    assert hass.states.get(f"number.{D}_stop_temp_normal").state == str(float(nibe.HWC_OFF[0]))
    assert hass.states.get(f"number.{D}_start_temp_normal").state == str(float(nibe.HWC_OFF[1]))
    assert coord.data["target_day"] == coord.p["ude_min_rumtemp"]
    off = float(hass.states.get(f"number.{D}_offset").state)
    assert off == nibe.to_offset(coord.p["ude_min_rumtemp"], coord.p["rum_dag_basis"], 1, coord.p["k_pr_trin"])


async def test_hot_water_now_forces_charge(hass, nibe_setup):
    _e, coord, _calls = nibe_setup
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.vp_smart_prisstyring"}, blocking=True)
    await hass.async_block_till_done()
    hass.states.async_set(f"sensor.{D}_hot_water_top_bt7", "40")
    await coord.async_hot_water_now()
    await coord.async_refresh()
    await hass.async_block_till_done()
    stop = float(hass.states.get(f"number.{D}_stop_temp_normal").state)
    assert float(hass.states.get(f"number.{D}_start_temp_normal").state) == stop - 1
    hass.states.async_set(f"sensor.{D}_hot_water_top_bt7", str(stop))          # nået: tilbage til hysterese
    await coord.async_refresh()
    await coord.async_refresh()
    assert coord._force_until is None


async def test_import_from_old_nibe_helpers_and_mirror(hass):
    _prices(hass)
    _nibe(hass)
    _fake_services(hass)
    s = hass.states.async_set
    s("input_number.vp_rum_dag_basis", "2.0")            # trin
    s("input_number.vp_rum_nat_basis", "0.0")
    s("input_number.vp_rum_billig_tillaeg", "1.0")
    s("input_number.vp_veto_forskydning", "4.0")
    s("input_number.vp_vand_hysterese", "6.0")
    s("input_number.vp_scop_start_varme", "45249")
    s("input_number.vp_scop_start_el", "9269")
    s("input_boolean.vp_smart_prisstyring", "off")
    s("input_boolean.vp_natsaenkning", "on")
    s("input_boolean.vp_ude", "off")
    s("input_text.vp_uge_mandag", "06:00-21:00")
    calls = []

    async def ib(call):
        calls.append((call.service, call.data["entity_id"]))
        s(call.data["entity_id"], "on" if call.service == "turn_on" else "off")
    hass.services.async_register("input_boolean", "turn_on", ib)
    hass.services.async_register("input_boolean", "turn_off", ib)
    entry, coord = await _start(hass)
    p = coord.p
    assert p["basis_forskydning"] == 2.0
    assert p["rum_dag_basis"] == 21                         # °C-basis bevares
    assert p["rum_nat_basis"] == 20.0                       # 21 + (0 − 2)·0,4 = 20,2 → 20
    assert p["rum_billig_tillaeg"] == 0.5                   # 1 trin · 0,4 K
    assert p["veto_temp"] == 22.0                           # 21 + (4 − 2)·0,4 = 21,8 → 22
    assert p["vand_hysterese"] == 6.0
    assert coord.sw["natsaenkning"] and not coord.sw["smart_prisstyring"]
    assert coord.texts["uge_mandag"] == "06:00-21:00"
    assert coord.scop_start == {"yh": 45249 - 9269, "eh": 9269, "yw": 0.0, "ew": 0.0}
    # opstart/gendannelse (ingen tidligere tilstand) overtages ikke
    hass.states.async_remove("input_boolean.vp_ude")
    await hass.async_block_till_done()
    s("input_boolean.vp_ude", "on")
    await hass.async_block_till_done()
    assert not coord.sw["ude"]
    s("input_boolean.vp_ude", "off")
    await hass.async_block_till_done()
    # spejling: kortets input_boolean → integrationens kontakt
    s("input_boolean.vp_ude", "on")
    await hass.async_block_till_done()
    assert coord.sw["ude"]
    # og omvendt
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.vp_natsaenkning"}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("input_boolean.vp_natsaenkning").state == "off"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_nibe_counters_follow_hour_meters(hass, nibe_setup):
    _e, coord, _c = nibe_setup
    t0 = coord.integrators["elforbrug_malt"].total
    hass.states.async_set(f"sensor.{E}_el_energy_used_for_heating_current_hour", "0.50")
    hass.states.async_set(f"sensor.{E}_el_energy_produced_for_heating_current_hour", "2.50")
    await coord.async_refresh()
    assert round(coord.integrators["elforbrug_malt"].total - t0, 3) == 0.2
    hass.states.async_set(f"sensor.{E}_el_energy_used_for_heating_current_hour", "0.05")   # ny time
    await coord.async_refresh()
    assert round(coord.integrators["elforbrug_malt"].total - t0, 3) == 0.25


async def test_away_toggle_with_control_off_restores_nibe(hass, nibe_setup):
    """Fravær slået til og fra med styringen slukket: NIBE tilbage til basis og eget varmtvandsniveau,
    også selvom et skrivekald fejler første gang; basis overtager ikke den midlertidige værdi."""
    _e, coord, calls = nibe_setup
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.vp_smart_prisstyring"}, blocking=True)
    await hass.async_block_till_done()
    hass.states.async_set(f"select.{D}_hot_water_demand", "Economy", {"options": ["Economy", "Normal", "Lux"]})
    hass.states.async_set(f"number.{D}_offset", "1")
    hass.states.async_set(f"number.{D}_stop_temp_normal", "50")
    hass.states.async_set(f"number.{D}_start_temp_normal", "43")
    coord._nibe_active, coord._sent = False, {}
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.vp_ude"}, blocking=True)
    await hass.async_block_till_done()
    assert float(hass.states.get(f"number.{D}_offset").state) == -10
    assert hass.states.get(f"select.{D}_hot_water_demand").state == "Normal"
    assert coord._nibe_prev_demand == "Economy"
    # slukket igen, men første skrivning fejler
    orig = coord._nibe_set
    fails = {"n": 1}

    async def flaky(domain, entity_id, value):
        if fails["n"]:
            fails["n"] -= 1
            return False
        return await orig(domain, entity_id, value)
    coord._nibe_set = flaky
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.vp_ude"}, blocking=True)
    await hass.async_block_till_done()
    assert coord._nibe_active                                         # ikke færdig: prøves igen
    coord._state_since = dt_util.utcnow() - timedelta(minutes=10)    # spejling ville ellers slå til
    assert coord.p["basis_forskydning"] == 1.0
    for _ in range(3):
        coord._sent = {k: (v, t - 400) for k, (v, t) in coord._sent.items()}   # myUplink har svaret
        await coord.async_refresh()
    assert hass.states.get(f"number.{D}_offset").state == "1.0"
    assert hass.states.get(f"select.{D}_hot_water_demand").state == "Economy"
    assert hass.states.get(f"number.{D}_stop_temp_normal").state in ("50", "50.0")
    assert not coord._nibe_active
    assert coord.p["basis_forskydning"] == 1.0


async def test_restore_waits_for_myuplink(hass, nibe_setup):
    """Fravær til/fra inden myUplink viser de nye værdier: tilbageskrivningen er ikke 'færdig' før det
    er sket, og basis overtager aldrig integrationens egne værdier."""
    _e, coord, calls = nibe_setup
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.vp_smart_prisstyring"}, blocking=True)
    await hass.async_block_till_done()
    hass.states.async_set(f"select.{D}_hot_water_demand", "Economy", {"options": ["Economy", "Normal", "Lux"]})
    hass.states.async_set(f"number.{D}_offset", "1")
    coord._nibe_active, coord._sent = False, {}
    delayed = []

    async def slow(self, domain, entity_id, value):      # myUplink: kaldet lykkes, men tilstanden kommer senere
        calls.append((entity_id, value))
        delayed.append((entity_id, value))
        return True
    with patch("custom_components.vaillant_smartstyring.coordinator.VaillantCoordinator._nibe_set", slow):
        await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.vp_ude"}, blocking=True)
        await hass.async_block_till_done()
        await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.vp_ude"}, blocking=True)
        await hass.async_block_till_done()
        assert coord._nibe_active                         # NIBE viser stadig basis, men der er lige sendt
        for eid, val in delayed:                          # nu dukker fraværsværdierne op
            st = hass.states.get(eid)
            hass.states.async_set(eid, str(float(val)) if eid.startswith("number.") else val,
                                  st.attributes if st else {})
        coord._state_since = dt_util.utcnow() - timedelta(minutes=10)
        await coord.async_refresh()
        assert coord.p["basis_forskydning"] == 1.0         # ikke spejlet fra −10
        assert coord._nibe_active
        assert (f"number.{D}_offset", 1) in calls[-4:] or any(c == (f"number.{D}_offset", 1) for c in calls)


async def test_legionella_runs_in_shadow_mode(hass, nibe_setup):
    """NIBE: legionella kører også med prisstyringen slukket: Normal 60/55 under kørslen, bagefter tilbage."""
    _e, coord, calls = nibe_setup
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.vp_smart_prisstyring"}, blocking=True)
    await hass.async_block_till_done()
    hass.states.async_set(f"select.{D}_hot_water_demand", "Economy", {"options": ["Economy", "Normal", "Lux"]})
    for k, v in (("offset", "1"), ("stop_temp_normal", "50"), ("start_temp_normal", "43")):
        hass.states.async_set(f"number.{D}_{k}", v)
    coord._nibe_active, coord._sent = False, {}
    coord.sw["legionella"] = True
    real_sleep = asyncio.sleep

    async def tick(*_a, **_k):
        await real_sleep(0.001)
    with patch("custom_components.vaillant_smartstyring.coordinator.asyncio.sleep", tick):
        now = dt_util.now()
        coord._legionella_start(now - timedelta(minutes=1), "fra", now)
        assert coord._charging
        await coord.async_refresh()
        for _ in range(20):
            await real_sleep(0.005)
        assert hass.states.get(f"number.{D}_stop_temp_normal").state == "60.0"
        assert hass.states.get(f"number.{D}_start_temp_normal").state == "55.0"       # NIBEs grænse
        assert hass.states.get(f"select.{D}_hot_water_demand").state == "Normal"
        assert hass.states.get(f"number.{D}_offset").state in ("1", "1.0")          # rummet urørt
        hass.states.async_set(f"sensor.{D}_hot_water_top_bt7", "60")               # 60 °C nået
        for _ in range(200):
            await real_sleep(0.005)
            if not coord._charging:
                break
        assert not coord._charging and coord.leg_last is not None
        for _ in range(3):
            coord._sent = {k: (v, t - 400) for k, (v, t) in coord._sent.items()}
            await coord.async_refresh()
    assert hass.states.get(f"number.{D}_stop_temp_normal").state == "50.0"
    assert hass.states.get(f"number.{D}_start_temp_normal").state == "43.0"
    assert hass.states.get(f"select.{D}_hot_water_demand").state == "Economy"
    assert not coord._nibe_active


async def test_interrupted_legionella_restarts_after_reboot(hass):
    """Genstart midt i legionella: låsen slippes, og forsøget nulstilles, så den kører igen."""
    from custom_components.vaillant_smartstyring.coordinator import VaillantCoordinator
    _prices(hass)
    _nibe(hass)
    now = dt_util.now()
    store = {"lock_until": (now + timedelta(hours=3)).isoformat(), "lock_target": 60,
             "leg_attempt": (now - timedelta(minutes=5)).isoformat(),
             "leg_last": (now - timedelta(days=14)).isoformat(), "seeded": True}
    with patch("homeassistant.helpers.storage.Store.async_load", return_value=store):
        entry, coord = await _start(hass)
    assert coord.leg_attempt is None
    assert coord.lock_until is not None and coord.lock_until <= dt_util.now()
    await hass.config_entries.async_unload(entry.entry_id)
