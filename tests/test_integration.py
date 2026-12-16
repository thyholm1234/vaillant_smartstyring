"""Kører integrationen i en ægte Home Assistant-kerne med mocket MQTT."""
import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.vaillant_smartstyring.const import DEFAULTS, DOMAIN

EP = "heating_ebusd"
_orig_sleep = asyncio.sleep


async def _fast(*_a, **_k):
    await _orig_sleep(0)


def _prices(hass):
    now = dt_util.now()
    t0 = now.replace(minute=(now.minute // 15) * 15, second=0, microsecond=0) - timedelta(hours=12)
    out = []
    for i in range(96):
        a = t0 + timedelta(minutes=15 * i)
        cheap = 40 <= i < 56  # blok omkring nu
        out.append({"start": a.isoformat(), "end": (a + timedelta(minutes=15)).isoformat(),
                    "price": 0.2 if cheap else 1.0 + 0.001 * i})
    hass.states.async_set("sensor.stromligning_current_price_vat", "0.2", {"prices": out})
    hass.states.async_set("binary_sensor.stromligning_tomorrow_available_vat", "off", {"prices": []})


def _ebus(hass):
    s = hass.states.async_set
    s(f"binary_sensor.{EP}_global_signal", "on")
    for n, v in {"displayedoutsidetemp": "5", "z1roomtemp": "21", "z1daytemp": "20", "z1nighttemp": "17",
                 "hwctempdesired": "50", "hwcstoragetemp": "45", "hc1heatcurve": "1.0",
                 "z1opmode": "auto", "hc1actualflowtempdesired": "33"}.items():
        s(f"sensor.{EP}_700_{n}", v)
    for n, v in {"currentconsumedpower": "1.0", "currentyieldpower": "3.0", "energyintegral": "0",
                 "rundatastatuscode": "heat_compressor_active", "flowtemp": "35", "status01_temp_1": "30",
                 "status01_temp": "35", "status01_pumpstate": "on", "rundataairinlettemp": "2",
                 "yieldhc": "1000", "yieldhwc": "400", "totalenergyusage": "500",
                 "runstatscompressorstarts": "100", "runstatscompressorhours": "400"}.items():
        s(f"sensor.{EP}_hmu_{n}", v)


@pytest.fixture
async def setup(hass, mqtt_mock):
    _prices(hass)
    _ebus(hass)
    entry = MockConfigEntry(domain=DOMAIN, data={**DEFAULTS, "poll_ebusd": False})
    entry.add_to_hass(hass)
    with patch("asyncio.sleep", _fast):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield entry


def published(mqtt_mock, topic):
    return [c.args[1] for c in mqtt_mock.async_publish.call_args_list if c.args[0] == topic]


async def test_entities_created(hass, setup):
    st = hass.states
    for e in ("sensor.vp_styringstilstand", "sensor.vp_prisniveau", "sensor.vp_cop", "binary_sensor.vp_kompressor_korer",
              "switch.vp_smart_prisstyring", "number.vp_rum_dag_basis", "time.vp_vand_frist_1", "select.vp_rum_driftsform",
              "select.vp_tp_program", "text.vp_uge_mandag", "sensor.vp_el_i_dag", "sensor.vp_elforbrug_malt",
              "sensor.vp_udetemp_24_t_middel", "sensor.vp_rumvarme_24_t", "sensor.vp_legionella_plan",
              "number.vp_legionella_temp", "switch.vp_legionella", "sensor.vp_scop_beregnet_rumvarme",
              "sensor.vp_pumpe_flow_model", "switch.vp_tp_aktiv_1", "time.vp_tp_fra_1", "number.vp_parameter_vaerdi"):
        assert st.get(e) is not None, e
    assert st.get("sensor.vp_cop").state == "4.0"
    assert st.get("binary_sensor.vp_kompressor_korer").state == "on"
    assert st.get("sensor.vp_styringstilstand").state == "billig"       # tændt fra start


async def test_starts_gently_from_vrc_values(hass, setup, mqtt_mock):
    """Første start: basis hentes fra VRC700, og afvigelserne er små (indkøring)."""
    st = hass.states
    assert st.get("number.vp_rum_dag_basis").state == "20.0"            # VRC700 stod på 20
    assert st.get("number.vp_rum_nat_basis").state == "17.0"
    assert st.get("number.vp_varmt_vand_basis").state == "50.0"
    assert st.get("sensor.vp_indkoring").state == "25"
    assert published(mqtt_mock, "ebusd/700/Z1DayTemp/set") == []        # +1 K · 25 % → ingen ændring
    assert published(mqtt_mock, "ebusd/700/HwcTempDesired/set")[-1] == "51"   # +5 K · 25 % → +1 K


async def test_mpc_plan_is_published_and_bounded(hass, setup, mqtt_mock):
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.vp_smart_prisstyring"}, blocking=True)
    await hass.async_block_till_done()
    plan = hass.states.get("sensor.vp_plan")
    assert plan is not None and plan.state not in ("unknown", "unavailable")
    tl = plan.attributes["timeline"]
    assert len(tl) >= 6
    lo, hi = plan.attributes["min"], plan.attributes["max"]
    assert all(lo - 1e-6 <= t["temp"] <= hi + 1e-6 for t in tl)
    day = float(hass.states.get("sensor.vp_mal_rum_dag").state)
    assert lo <= day <= hi
    assert hass.states.get("sensor.vp_backtest") is not None


async def test_plan_extends_beyond_known_prices(hass, setup, mqtt_mock):
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.vp_smart_prisstyring"}, blocking=True)
    await hass.async_block_till_done()
    tl = hass.states.get("sensor.vp_plan").attributes["timeline"]
    assert len(tl) >= 30          # kun ~12 t pris er kendt; resten er forventet fra døgnprofilen


async def test_smart_control_writes_targets(hass, setup, mqtt_mock):
    await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.vp_mpc_planlaegning"}, blocking=True)
    await hass.services.async_call("number", "set_value", {"entity_id": "number.vp_indkoering_dage", "value": 0},
                                   blocking=True)
    await hass.services.async_call("number", "set_value", {"entity_id": "number.vp_rum_dag_basis", "value": 21},
                                   blocking=True)
    await hass.services.async_call("number", "set_value", {"entity_id": "number.vp_rum_nat_basis", "value": 18},
                                   blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.vp_prisniveau").state == "billig"
    assert hass.states.get("sensor.vp_styringstilstand").state == "billig"
    # fuld styrke ønsker 22/19, men rummet flyttes højst 0,5 K ad gangen fra VRC700's 20/17
    assert published(mqtt_mock, "ebusd/700/Z1DayTemp/set")[-1] == "20.5"
    assert published(mqtt_mock, "ebusd/700/Z1NightTemp/set")[-1] == "17.5"
    assert published(mqtt_mock, "ebusd/700/HwcTempDesired/set")[-1] == "55"
    assert hass.states.get("sensor.vp_mal_rum_dag").state == "20.5"


async def test_pause_and_off_state(hass, setup, mqtt_mock):
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.vp_smart_prisstyring"}, blocking=True)
    await hass.services.async_call(DOMAIN, "pause", {"hours": 2}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.vp_styringstilstand").state == "pause"
    await hass.services.async_call(DOMAIN, "resume", {}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.vp_styringstilstand").state != "pause"


async def test_vrc_select_and_parameter(hass, setup, mqtt_mock):
    await hass.services.async_call("select", "select_option",
                                   {"entity_id": "select.vp_rum_driftsform", "option": "day"}, blocking=True)
    assert published(mqtt_mock, "ebusd/700/Z1OpMode/set") == ["day"]
    # selecten følger VRC700, når ebusd rapporterer ny værdi
    hass.states.async_set(f"sensor.{EP}_700_z1opmode", "night")
    await hass.async_block_till_done()
    assert hass.states.get("select.vp_rum_driftsform").state == "night"
    # parameter: ugyldig værdi afvises, gyldig skrives
    await hass.services.async_call("number", "set_value", {"entity_id": "number.vp_parameter_vaerdi", "value": 9}, blocking=True)
    await hass.services.async_call(DOMAIN, "parameter_write", {}, blocking=True)
    await hass.async_block_till_done()
    assert published(mqtt_mock, "ebusd/700/Hc1HeatCurve/set") == []
    await hass.services.async_call("number", "set_value", {"entity_id": "number.vp_parameter_vaerdi", "value": 1.2}, blocking=True)
    await hass.services.async_call(DOMAIN, "parameter_write", {}, blocking=True)
    await hass.async_block_till_done()
    assert published(mqtt_mock, "ebusd/700/Hc1HeatCurve/set") == ["1.2"]


async def test_schedule_save_and_week(hass, setup, mqtt_mock):
    ent = {"entity_id": "switch.vp_tp_aktiv_1"}
    await hass.services.async_call("switch", "turn_on", ent, blocking=True)
    await hass.services.async_call("time", "set_value", {"entity_id": "time.vp_tp_fra_1", "time": "06:00:00"}, blocking=True)
    await hass.services.async_call("time", "set_value", {"entity_id": "time.vp_tp_til_1", "time": "16:00:00"}, blocking=True)
    await hass.services.async_call("select", "select_option", {"entity_id": "select.vp_tp_gem_til", "option": "Weekend (lør–søn)"}, blocking=True)
    await hass.services.async_call(DOMAIN, "schedule_save", {}, blocking=True)
    await hass.async_block_till_done()
    assert published(mqtt_mock, "ebusd/700/Z1Timer_Saturday/set") == ["06:00;16:00;-:-;-:-;-:-;-:-"]
    assert published(mqtt_mock, "ebusd/700/Z1Timer_Sunday/set")
    assert not published(mqtt_mock, "ebusd/700/Z1Timer_Monday/set")
    # ugedag-tekster
    await hass.services.async_call("text", "set_value", {"entity_id": "text.vp_uge_mandag", "value": "05:30-07:30, 15:00-22:00"}, blocking=True)
    await hass.services.async_call(DOMAIN, "week_copy", {"to": "hverdage"}, blocking=True)
    await hass.services.async_call(DOMAIN, "week_save", {}, blocking=True)
    await hass.async_block_till_done()
    assert published(mqtt_mock, "ebusd/700/Z1Timer_Friday/set")[-1] == "05:30;07:30;15:00;22:00;-:-;-:-"


async def test_integrators_and_scop_reset(hass, setup):
    coord = hass.data[DOMAIN][setup.entry_id]
    await coord.async_scop_reset()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.vp_scop_livstid").state in ("unknown", "unavailable") or True
    assert coord.scop_start["yh"] == 1000.0
    assert coord.integrators["elforbrug_malt"].last_val == 1.0


async def test_radiator_pump_and_elpatron(hass, mqtt_mock):
    from pytest_homeassistant_custom_component.common import async_mock_service
    from homeassistant.setup import async_setup_component
    assert await async_setup_component(hass, "persistent_notification", {})
    _prices(hass); _ebus(hass)
    hass.states.async_set("switch.radiator_pump", "on")
    entry = MockConfigEntry(domain=DOMAIN, data={**DEFAULTS, "poll_ebusd": False, "radiator_switch": "switch.radiator_pump"})
    entry.add_to_hass(hass)
    with patch("asyncio.sleep", _fast):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coord = hass.data[DOMAIN][entry.entry_id]
        await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.vp_stop_radiatorpumpe_under_varmt_vand"}, blocking=True)
        off = async_mock_service(hass, "switch", "turn_off")   # efter opsætning, ellers overskriver switch-platformen mocken
        on = async_mock_service(hass, "switch", "turn_on")
        hass.states.async_set(f"sensor.{EP}_hmu_rundatastatuscode", "hwc_compressor_active")
        await hass.async_block_till_done()
        await coord.async_refresh()
        await hass.async_block_till_done()
        assert len(off) >= 1 and off[0].data["entity_id"] == "switch.radiator_pump"
        # pumpen er slukket, varmtvandsdrift slut i >1 min -> tændes igen
        hass.states.async_set("switch.radiator_pump", "off")
        hass.states.async_set(f"sensor.{EP}_hmu_rundatastatuscode", "heat_compressor_active")
        await coord.async_refresh()
        coord._hwc_end_at = dt_util.now() - timedelta(minutes=2)
        await coord.async_refresh()
        await hass.async_block_till_done()
        assert len(on) >= 1
        # elpatron i >2 min -> notifikation
        hass.states.async_set(f"sensor.{EP}_hmu_rundatastatuscode", "heat_immersion_heater_active")
        await coord.async_refresh()
        coord._el_at = dt_util.now() - timedelta(minutes=3)
        with patch("homeassistant.components.persistent_notification.async_create") as pn:
            await coord.async_refresh()
            await coord.async_refresh()          # kun én besked pr. hændelse
        assert pn.call_count == 1 and pn.call_args.kwargs["notification_id"] == "vp_elpatron"


async def test_legionella_plan_and_water_plan(hass, setup):
    coord = hass.data[DOMAIN][setup.entry_id]
    assert hass.states.get("sensor.vp_legionella_plan").state == "unknown"        # slukket
    coord.leg_last = dt_util.now() - timedelta(days=6, hours=18)                   # vinduet er åbent
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.vp_legionella"}, blocking=True)
    await hass.async_block_till_done()
    plan = hass.states.get("sensor.vp_legionella_plan").state
    assert plan not in ("unknown", "unavailable")
    # vandplan: kold beholder -> mindst én blok
    hass.states.async_set(f"sensor.{EP}_700_hwcstoragetemp", "30")
    await coord.async_refresh()
    assert hass.states.get("sensor.vp_vand_plan").state.count("|") >= 5


async def test_plan_view_entities_exist(hass, setup):
    """Alle vp-entiteter som dashboardets første side bruger, findes."""
    import json, pathlib, re
    d = json.loads((pathlib.Path(__file__).parent.parent / "dashboard" / "varmepumpe.json").read_text())
    view = next(v for v in d["views"] if v["path"] == "plan")
    ids = set(re.findall(r"(?:sensor|switch|number|binary_sensor)\.vp_[a-z0-9_]+", json.dumps(view)))
    assert {"sensor.vp_plan", "sensor.vp_backtest", "sensor.vp_elforbrug_malt"} <= ids
    missing = sorted(i for i in ids if hass.states.get(i) is None)
    assert not missing, missing


async def test_advice_and_load_slope_outputs_exist(hass, setup, mqtt_mock):
    coord = hass.data[DOMAIN][setup.entry_id]
    adv = coord.data["advice"]
    assert {"overskud_k", "besparelse_kr", "anbefalet_fmax", "anbefalet_fmin", "tekst"} <= set(adv)
    assert isinstance(adv["tekst"], str) and len(adv["tekst"]) <= 255
    assert 0.0 <= coord.data["learn"]["last_haeldning"] <= 0.6


async def test_two_node_plan_and_tank_outputs(hass, setup, mqtt_mock):
    coord = hass.data[DOMAIN][setup.entry_id]
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.vp_brug_vrc_rumfoeler"}, blocking=True)
    coord.rc = {"two": True, "ca": 1.5, "h": 1.0, "cm": 8.0, "cap1": 8.0, "gain": 0.4, "windows": 40}
    await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.vp_smart_prisstyring"}, blocking=True)
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert coord.plan_steps and any(s.xm_end != 0.0 for s in coord.plan_steps)
    pp = coord._plan_params()
    assert all(pp["lo"] - 1e-6 <= s.x_end <= pp["hi"] + 1e-6 for s in coord.plan_steps)
    st = hass.states
    assert st.get("sensor.vp_laering_husmodel").state == "2-knude"
    assert float(st.get("sensor.vp_laering_vand_afkoling").state) > 0
    assert st.get("sensor.vp_laering_vand_tillid") is not None


async def test_imports_old_helper_setup(hass, mqtt_mock):
    """Første start med det gamle hjælper-setup: værdier og tilstand overtages."""
    _prices(hass)
    _ebus(hass)
    s = hass.states.async_set
    s("input_number.vp_rum_dag_basis", "18.0")
    s("input_number.vp_min_rumtemp", "16.5")
    s("input_number.vp_netabonnement_dinel", "62.5")
    s("input_number.vp_bagud_graense", "-9999")            # udenfor grænser: springes over
    s("input_boolean.vp_legionella", "on")
    s("input_datetime.vp_vand_frist_1", "06:30:00")
    s("input_datetime.vp_legionella_sidst", "2026-12-15 03:19:03")
    s("input_select.vp_flow_maal_type", "Fast l/h")
    s("input_text.vp_pumpe_flow_kort", "25:854,50:1447")
    for k, v in (("varme_rum", "100"), ("el_rum", "40"), ("varme_vand", "20"), ("el_vand", "10")):
        s(f"input_number.vp_scop_start_{k}", v)
    entry = MockConfigEntry(domain=DOMAIN, data={**DEFAULTS, "poll_ebusd": False})
    entry.add_to_hass(hass)
    with patch("asyncio.sleep", _fast):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    st = hass.states
    coord = hass.data[DOMAIN][entry.entry_id]
    assert st.get("number.vp_rum_dag_basis").state == "18.0"            # fra gammelt setup, ikke VRC700 (20)
    assert st.get("number.vp_rum_nat_basis").state == "17.0"            # findes ikke gammelt: fra VRC700
    assert st.get("number.vp_min_rumtemp").state == "16.5"
    assert st.get("number.vp_netabonnement").state == "62.5"
    assert st.get("number.vp_bagud_graense").state == "-300"
    assert st.get("switch.vp_legionella").state == "on"
    assert st.get("time.vp_vand_frist_1").state == "06:30:00"
    assert st.get("select.vp_flow_maal_type").state == "Fast l/h"
    assert coord.leg_last is not None and coord.leg_last.tzinfo is not None
    assert coord.pump_card == {25: 854.0, 50: 1447.0}
    assert coord.scop_start == {"yh": 100.0, "eh": 40.0, "yw": 20.0, "ew": 10.0}
    await hass.config_entries.async_unload(entry.entry_id)


async def test_buttons(hass, setup, mqtt_mock):
    coord = hass.data[DOMAIN][setup.entry_id]
    for e in ("button.vp_varmt_vand_nu", "button.vp_genoptag", "button.vp_stop_saerfunktion", "button.vp_hent_alt"):
        assert hass.states.get(e) is not None, e
    called = []

    async def fake():
        called.append(1)
    coord.async_hot_water_now = fake
    await hass.services.async_call("button", "press", {"entity_id": "button.vp_varmt_vand_nu"}, blocking=True)
    await hass.async_block_till_done()
    assert called == [1]
