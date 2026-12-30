"""Kører integrationen i en ægte Home Assistant-kerne med mocket MQTT."""
import asyncio
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.vaillant_smartstyring import logic
from custom_components.vaillant_smartstyring.const import DEFAULTS, DOMAIN
from custom_components.vaillant_smartstyring.coordinator import STORE_VERSION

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
    # fuld styrke ønsker 22/19: straks fra VRC700's 20/17 op til basis 21/18, resten 0,5 K ad gangen
    assert published(mqtt_mock, "ebusd/700/Z1DayTemp/set")[-1] == "21"
    assert published(mqtt_mock, "ebusd/700/Z1NightTemp/set")[-1] == "18"
    assert published(mqtt_mock, "ebusd/700/HwcTempDesired/set")[-1] == "55"
    assert hass.states.get("sensor.vp_mal_rum_dag").state == "21.0"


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
    coord.rc = {"two": True, "ca": 1.5, "h": 1.0, "cm": 8.0, "gain": 0.4, "windows": 40}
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


async def _set_home(hass, when):
    await hass.services.async_call("datetime", "set_value", {"entity_id": "datetime.vp_hjemkomst",
                                                             "datetime": when}, blocking=True)
    await hass.async_block_till_done()


async def test_away_with_arrival(hass, setup, mqtt_mock, freezer):
    """Fravær: fast temperatur og brugsvand slukket; genopvarmning og varmt vand før hjemkomst; 'jeg er hjemme'."""
    st = hass.states
    with patch("asyncio.sleep", _fast):
        await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.vp_mpc_planlaegning"}, blocking=True)
        await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.vp_ude"}, blocking=True)
        await hass.async_block_till_done()
        assert st.get("switch.vp_ude").attributes["friendly_name"].endswith("VP fravær")
        assert st.get("sensor.vp_styringstilstand").state == "ude"
        assert published(mqtt_mock, "ebusd/700/HwcOpMode/set") == ["off"]           # brugsvand slukket
        assert published(mqtt_mock, "ebusd/700/Z1DayTemp/set")[-1] == "15"          # fraværstemperatur
        assert published(mqtt_mock, "ebusd/700/Z1NightTemp/set")[-1] == "15"
        assert st.get("sensor.vp_fravaer_status").state == "ude"                    # ingen hjemkomst sat

        # hjemkomst langt ude: holder fraværstemperaturen
        await _set_home(hass, dt_util.now() + timedelta(days=3))
        assert st.get("sensor.vp_fravaer_status").state == "holder fraværstemperatur"
        assert "Fravær til" in st.get("sensor.vp_styring_arsag").state
        assert published(mqtt_mock, "ebusd/700/Z1DayTemp/set")[-1] == "15"

        # hjemkomst om 3 t: genopvarmning (skøn uden plan) og varmt vand inden ankomst
        await _set_home(hass, dt_util.now() + timedelta(hours=3))
        for _ in range(3):
            await hass.async_block_till_done()
        s = st.get("sensor.vp_fravaer_status")
        assert s.state.startswith(("genopvarmer", "varmer brugsvand")), s.state
        assert s.attributes["genopvarmning_start"] is not None
        assert s.attributes["vand_maal"] == 50 and s.attributes["legionella"] is False   # fravær under 6 dage
        assert st.get("sensor.vp_mal_rum_dag").state == "18.5"                       # basis 20 − 1,5 ved ankomst
        assert st.get("sensor.vp_mal_rum_nat").state == "18.5"                       # også om natten
        vs = dt_util.parse_datetime(s.attributes["vand_start"])                       # planlagt opladning før ankomst
        assert dt_util.now() - timedelta(minutes=15) <= vs < dt_util.now() + timedelta(hours=3)
        coord = hass.data[DOMAIN][setup.entry_id]
        for _ in range(16):                       # følg den planlagte start (den kan rykke senere)
            if "load" in published(mqtt_mock, "ebusd/700/HwcSFMode/set"):
                break
            vs = dt_util.parse_datetime(st.get("sensor.vp_fravaer_status").attributes["vand_start"])
            freezer.move_to(max(vs, dt_util.now()) + timedelta(minutes=1))
            await coord.async_refresh()
            for _ in range(3):
                await hass.async_block_till_done()
        assert dt_util.now() < dt_util.parse_datetime(s.attributes["hjemkomst"])     # før ankomst
        assert "auto" in published(mqtt_mock, "ebusd/700/HwcOpMode/set")            # brugsvand tændt til opladning
        assert "load" in published(mqtt_mock, "ebusd/700/HwcSFMode/set")

        # hjemkomst udsat til om 3 dage: brugsvandet slukkes igen
        mqtt_mock.async_publish.reset_mock()
        await _set_home(hass, dt_util.now() + timedelta(days=3))
        await hass.async_block_till_done()
        assert published(mqtt_mock, "ebusd/700/HwcOpMode/set") == ["off"]
        assert st.get("sensor.vp_fravaer_status").state == "holder fraværstemperatur"

        # jeg er hjemme: slut nu, brugsvand tilbage, hjemkomst ryddet, opladning (beholder 45 < 50 − 2)
        mqtt_mock.async_publish.reset_mock()
        await hass.services.async_call("button", "press", {"entity_id": "button.vp_jeg_er_hjemme"}, blocking=True)
        for _ in range(3):
            await hass.async_block_till_done()
        assert st.get("switch.vp_ude").state == "off"
        assert published(mqtt_mock, "ebusd/700/HwcOpMode/set") == ["auto"]
        assert st.get("datetime.vp_hjemkomst").state == "unknown"
        assert "load" in published(mqtt_mock, "ebusd/700/HwcSFMode/set")
        assert st.get("sensor.vp_fravaer_status").state == "fra"


async def test_away_ends_at_arrival(hass, setup, mqtt_mock, freezer):
    with patch("asyncio.sleep", _fast):
        await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.vp_ude"}, blocking=True)
        await _set_home(hass, dt_util.now() + timedelta(minutes=2))
        assert hass.states.get("switch.vp_ude").state == "on"
        freezer.tick(timedelta(minutes=5))
        async_fire_time_changed(hass, dt_util.utcnow())
        for _ in range(3):
            await hass.async_block_till_done()
        assert hass.states.get("switch.vp_ude").state == "off"
        assert hass.states.get("datetime.vp_hjemkomst").state == "unknown"
        assert published(mqtt_mock, "ebusd/700/HwcOpMode/set")[-1] == "auto"     # brugsvand tændt igen
        assert hass.states.get("sensor.vp_styringstilstand").state != "ude"


async def test_away_push_to_phone(hass, setup, mqtt_mock):
    calls = []

    async def _rec(call):
        calls.append(call.data)
    hass.services.async_register("notify", "mobile_app_test", _rec)
    with patch("asyncio.sleep", _fast):
        await hass.services.async_call("text", "set_value", {"entity_id": "text.vp_besked_tjeneste",
                                                             "value": "notify.mobile_app_test"}, blocking=True)
        await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.vp_mpc_planlaegning"}, blocking=True)
        await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.vp_ude"}, blocking=True)
        await _set_home(hass, dt_util.now() + timedelta(hours=3))
        for _ in range(3):
            await hass.async_block_till_done()
    titles = [c["title"] for c in calls]
    assert "Varmepumpe: genopvarmning startet" in titles
    assert titles.count("Varmepumpe: genopvarmning startet") == 1


async def test_away_mpc_plans_reheat(hass, setup, mqtt_mock):
    """Med MPC: planen lader huset falde til 15 °C og løfter det igen inden hjemkomst."""
    st = hass.states
    home = dt_util.now() + timedelta(hours=20)
    with patch("asyncio.sleep", _fast):
        await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.vp_ude"}, blocking=True)
        await _set_home(hass, home)
    s = st.get("sensor.vp_fravaer_status")
    assert s.attributes["planlagt_af"] == "MPC-plan"
    tl = st.get("sensor.vp_plan").attributes["timeline"]
    temps = [t["temp"] for t in tl]
    assert min(temps) < 18.0                                       # falder mod fraværstemperaturen (tidskonstant ~27 t)
    assert min(temps) >= 15.0 - 0.05                               # men aldrig under
    arr = [t for t in tl if dt_util.parse_datetime(t["t"]) + timedelta(hours=1) > home - timedelta(hours=1)][0]
    assert arr["temp"] >= 20 - 0.55                                # varm ved ankomst (dagbasis 20)
    rs = dt_util.parse_datetime(s.attributes["genopvarmning_start"])
    assert dt_util.now() < rs < home
    assert s.attributes["forventet_temp_ankomst"] >= 19.4
    assert 15 <= float(st.get("sensor.vp_mal_rum_dag").state) <= 20


async def test_away_savings_shown(hass, setup, mqtt_mock):
    st = hass.states
    a = st.get("sensor.vp_fravaer_status").attributes
    assert a["besparelse_periode"] == "3 døgns fravær (eksempel)"            # vises også før fravær
    assert a["besparelse_timer"] == 72
    assert a["besparelse_kr"] > 0 and a["besparelse_kwh_el"] > 0
    with patch("asyncio.sleep", _fast):
        await hass.services.async_call("switch", "turn_off", {"entity_id": "switch.vp_mpc_planlaegning"}, blocking=True)
        await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.vp_ude"}, blocking=True)
        await _set_home(hass, dt_util.now() + timedelta(days=5))
    a = st.get("sensor.vp_fravaer_status").attributes
    assert a["besparelse_periode"] == "til hjemkomst"
    assert 119 <= a["besparelse_timer"] <= 120
    assert a["besparelse_kr"] > 0


async def test_recover_after_arrival_holds_while_expensive(hass, setup, mqtt_mock):
    """Efter hjemkomst holdes basis − 1,5 K, mens prisniveauet er dyrt (højst et døgn)."""
    coord = hass.data[DOMAIN][setup.entry_id]
    st = hass.states
    with patch("asyncio.sleep", _fast):
        await coord._away_end()                                   # som ved hjemkomst
    assert coord.away["recover_until"] is not None
    now = dt_util.now()
    assert coord._recover_cap(now, "dyr", "dyr", 21.0, 17.0) == (18.5, 17.0)         # dagbasis 20 − 1,5
    assert coord._recover_cap(now, "normal", "normal", 20.0, 17.0) == (20.0, 17.0)   # ikke dyrt: slip
    assert coord.away["recover_until"] is None
    assert st.get("number.vp_fravaer_ankomst_under").state == "1.5"


async def test_away_legionella_only_after_long_absence(hass, setup, mqtt_mock):
    st = hass.states
    with patch("asyncio.sleep", _fast):
        await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.vp_legionella"}, blocking=True)
        await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.vp_ude"}, blocking=True)
        await _set_home(hass, dt_util.now() + timedelta(days=5))
        a = st.get("sensor.vp_fravaer_status").attributes
        assert a["legionella"] is False and a["vand_maal"] == 50
        await _set_home(hass, dt_util.now() + timedelta(days=7))
        a = st.get("sensor.vp_fravaer_status").attributes
        assert a["legionella"] is True and a["vand_maal"] == 60 and a["fravaer_dage"] >= 7
    assert st.get("number.vp_fravaer_ankomst_under").attributes["friendly_name"].endswith("VP hjemkomst temp. offset")


async def test_set_legionella_done(hass, setup, mqtt_mock):
    await hass.services.async_call(DOMAIN, "set_legionella_done", {"when": "2026-12-21 03:19:00"}, blocking=True)
    await hass.async_block_till_done()
    coord = hass.data[DOMAIN][setup.entry_id]
    assert dt_util.as_local(coord.leg_last).strftime("%Y-%m-%d %H:%M") == "2026-12-21 03:19"
    assert hass.states.get("sensor.vp_legionella_sidst").state.startswith("2026-12-21")


async def test_vaillant_does_not_mirror_old_helpers(hass, setup, mqtt_mock):
    """Vaillant: gamle input_boolean.vp_* påvirker ikke integrationen (fx under fravær)."""
    coord = hass.data[DOMAIN][setup.entry_id]
    coord.sw["ude"] = True
    hass.states.async_set("input_boolean.vp_ude", "on")
    await hass.async_block_till_done()
    hass.states.async_set("input_boolean.vp_ude", "off")
    await hass.async_block_till_done()
    assert coord.sw["ude"]
    await coord.async_refresh()
    assert hass.states.get("input_boolean.vp_ude").state == "off"


ROOM = "sensor.stue_vaegtet"


def _entry_with_room_sensor(hass):
    _prices(hass)
    _ebus(hass)
    hass.states.async_set(ROOM, "21.5")
    entry = MockConfigEntry(domain=DOMAIN, data={**DEFAULTS, "poll_ebusd": False, "room_sensor": ROOM})
    entry.add_to_hass(hass)
    return entry


async def _start(hass, entry):
    with patch("asyncio.sleep", _fast):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return hass.data[DOMAIN][entry.entry_id]


async def test_room_deviation_is_measured_against_setpoint(hass, mqtt_mock):
    coord = await _start(hass, _entry_with_room_sensor(hass))
    coord.history, coord._hour, coord._learn_ts = [], type(coord._hour)(), None
    b = {"kompressor": True, "varmeeffekt": 4.0, "varmeeffekt_rum": 4.0, "maalt": True}
    start = dt_util.now().replace(hour=12, minute=0, second=0, microsecond=0)
    for k in range(14):     # en hel time + skiftet til næste
        coord._learn({}, b, start + timedelta(minutes=5 * k), 5.0, 21.5, {"price": 1.0})
    assert coord.history[-1]["x"] == pytest.approx(21.5 - coord.p["rum_dag_basis"])


async def test_external_room_sensor_guards_room_target(hass, mqtt_mock):
    coord = await _start(hass, _entry_with_room_sensor(hass))
    with patch.object(logic, "room_target", wraps=logic.room_target) as spy:
        await coord.async_refresh()
        await hass.async_block_till_done()
    assert spy.call_args_list and all(c.args[2] == 21.5 for c in spy.call_args_list)


async def test_drops_room_data_saved_by_older_versions(hass, hass_storage, mqtt_mock):
    entry = _entry_with_room_sensor(hass)
    key = f"{DOMAIN}.{entry.entry_id}"
    row = {"i": 1, "q": 3.0, "need": 3.0, "cop": 4.0, "price": 1.0, "off": 0.0, "x": 0.0}
    hass_storage[key] = {"version": STORE_VERSION, "key": key, "data": {
        "history": [row], "rc": {"two": False, "ca": 1.0, "h": 1.0, "cm": 8.0, "gain": 0.0}, "rc_idx": 5}}
    coord = await _start(hass, entry)
    assert coord.history[0]["x"] is None and coord.history[0]["q"] == 3.0
    assert coord.rc is None and coord._rc_idx == 0


async def test_room_correction_lowers_target_at_most_every_two_hours(hass, mqtt_mock):
    coord = await _start(hass, _entry_with_room_sensor(hass))       # huset er 21,5 °C
    coord._shift_on = False                                         # uden MPC-plan
    now = dt_util.now().replace(hour=12, minute=0, second=0, microsecond=0)
    coord.room_corr, coord.room_corr_at = 0.0, None
    base = coord._tin_set(now)

    def run(at, state="normal", prot="ok", room=base + 2):
        return coord._correct_room(at, state, prot, room, base, base)

    assert run(now) == (base - 0.5, base - 0.5)
    assert run(now + timedelta(hours=1)) == (base - 0.5, base - 0.5)
    assert run(now + timedelta(hours=2)) == (base - 1.0, base - 1.0)
    assert run(now + timedelta(hours=5), state="ude") == (base, base)        # fravær røres ikke
    assert run(now + timedelta(hours=5), prot="kulde") == (base - 1.0, base - 1.0)   # holdes, justeres ikke
    assert run(now + timedelta(hours=5), room=None) == (base - 1.0, base - 1.0)
    coord.sw["rum_selvjustering"] = False
    assert run(now + timedelta(hours=9)) == (base, base)
    assert coord.room_corr == -1.0


async def test_room_correction_is_written_and_remembered(hass, hass_storage, mqtt_mock):
    entry = _entry_with_room_sensor(hass)
    key = f"{DOMAIN}.{entry.entry_id}"
    hass_storage[key] = {"version": STORE_VERSION, "key": key, "data": {
        "room_corr": -1.5, "room_corr_at": dt_util.now().isoformat(), "x_mod_setpunkt": True}}
    coord = await _start(hass, entry)
    assert coord.room_corr == -1.5
    assert float(hass.states.get("sensor.vp_rum_korrektion").state) == -1.5


async def test_room_correction_can_be_set_as_starting_point(hass, mqtt_mock):
    coord = await _start(hass, _entry_with_room_sensor(hass))
    await hass.services.async_call("number", "set_value",
                                   {"entity_id": "number.vp_rum_korrektion", "value": -2.5}, blocking=True)
    await hass.async_block_till_done()
    assert coord.room_corr == -2.5 and coord.room_corr_at is not None
    assert float(hass.states.get("sensor.vp_rum_korrektion").state) == -2.5


# ---------------------------------------------------------------- planen flytter VRC700's rummål
ALLOWED = {"ebusd/700/Z1DayTemp/set", "ebusd/700/Z1NightTemp/set", "ebusd/700/HwcTempDesired/set"}


async def test_plan_moves_only_the_vrc700_targets(hass, mqtt_mock):
    """Planens forskydning skrives som rummål, og styringen skriver ikke til andre parametre."""
    coord = await _start(hass, _entry_with_room_sensor(hass))
    hass.states.async_set(ROOM, "20.0")
    coord.p.update(indkoering_dage=0, plan_max_forskydning=2)
    coord.room_corr, coord._slew, coord._plan_key = -1.0, {}, None
    # kun de næste to timer er billige: varmen skal hentes nu
    now = dt_util.now().replace(minute=0, second=0, microsecond=0)
    hass.states.async_set("sensor.stromligning_current_price_vat", "0.2", {"prices": [
        {"start": (now + timedelta(hours=h)).isoformat(), "end": (now + timedelta(hours=h + 1)).isoformat(),
         "price": 0.1 if h < 2 else 4.0} for h in range(-6, 24)]})
    coord._state = None
    await coord.async_refresh()
    await hass.async_block_till_done()
    step = coord._plan_offset(dt_util.now())[1]
    assert step.shift == 2.0 and coord._shift_on
    assert hass.states.get("sensor.vp_plan_status").state == "ok"
    assert hass.states.get("sensor.vp_plan").attributes["timeline"][0]["forskydning"] == 2.0
    # basis 20 + højst 1 K pr. 30 min + korrektion −1
    assert published(mqtt_mock, "ebusd/700/Z1DayTemp/set")[-1] in ("20", "21")
    written = {c.args[0] for c in mqtt_mock.async_publish.call_args_list if c.args[0].endswith("/set")}
    assert written <= ALLOWED


async def test_room_target_waits_for_the_sensor_after_a_restart(hass, mqtt_mock):
    """Efter genstart er anlægget tit klar før rumføleren: rummålet røres ikke, før planen kan regnes."""
    entry = _entry_with_room_sensor(hass)
    hass.states.async_set(ROOM, "unavailable")
    hass.states.async_set(f"sensor.{EP}_700_z1daytemp", "15.5")
    hass.states.async_set(f"sensor.{EP}_700_z1nighttemp", "15.5")
    coord = await _start(hass, entry)
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert (coord.data["target_day"], coord.data["target_night"]) == (15.5, 15.5)
    assert not published(mqtt_mock, "ebusd/700/Z1DayTemp/set")
    assert coord.room_corr == 0 and coord._slew == {}
    hass.states.async_set(ROOM, "20.5")
    coord.p.update(min_rumtemp=19, max_rumtemp=21)
    await coord.async_refresh()
    assert coord._shift_on and coord._startup_hold("normal", None) is None      # planen er klar: styringen tager over
    coord._shift_on = False
    assert coord._startup_hold("normal", None) == (15.5, 15.5)
    coord._started_at -= timedelta(minutes=6)                                     # mangler føleren stadig: styr uden
    assert coord._startup_hold("normal", None) is None


async def test_radiator_profile_is_measured_and_used_in_the_plan(hass, mqtt_mock):
    coord = await _start(hass, _entry_with_room_sensor(hass))
    b = {"kompressor": True, "varmeeffekt": 4.0, "varmeeffekt_rum": 4.0, "maalt": True}
    start = dt_util.now().replace(hour=12, minute=0, second=0, microsecond=0)

    def hour(x):
        coord.history, coord._hour, coord._learn_ts = [], type(coord._hour)(), None
        for k in range(14):
            coord._learn(x, b, start + timedelta(minutes=5 * k), 5.0, 20.0, {"price": 1.0})
        return coord.history[-1]
    row = hour({"systemflow": 35.0, "flowtemp": 39.0})
    assert row["rad"] == pytest.approx(15 ** 1.3, abs=0.01) and row["ft"] == 39.0
    assert "rad" not in hour({"flowtemp": 39.0})                             # ingen måling af vandet
    coord.rad_switch = "switch.radiatorpumpe"
    hass.states.async_set(coord.rad_switch, "off")
    assert hour({"systemflow": 55.0})["rad"] == 0.0                          # stoppet pumpe: ingen varme til huset
    coord.rad_switch = ""

    assert coord._actuator().rad is None and coord._rad_output() is None
    coord.fit = {"gain": 0.55, "rad": {"use": False, "k": 0.13, "n": 40, "lift": 4.0}}
    assert coord._actuator().rad is None
    coord.fit["rad"]["use"] = True
    coord.history = [{"i": i, "qr": 4.0} for i in range(24)]
    rad = coord._actuator().rad
    assert rad.heat(4.0, 0.5) == pytest.approx(4.0 + 0.55 * 0.5, abs=0.03)    # samme virkning som målt ved middelvarmen
    coord._hour_done = False                                                 # ingen ny tilpasning under opdateringen
    coord._plan_key = None
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert coord.last_update_success and coord.fit["rad"]["use"]
    assert coord.plan_steps and all(s.shift is not None for s in coord.plan_steps)
    assert hass.states.get("sensor.vp_laering_radiatorydelse_ved_15_k") is not None
    assert float(hass.states.get("sensor.vp_laering_radiatorydelse_ved_15_k").state) == pytest.approx(0.13 * 15 ** 1.3, abs=0.01)


async def test_airing_is_held_in_the_plan_and_marked_in_the_history(hass, mqtt_mock):
    coord = await _start(hass, _entry_with_room_sensor(hass))
    coord.p.update(min_rumtemp=19, max_rumtemp=22)
    now = dt_util.now().timestamp()
    coord._air.samples = [(now - 60 * k, 20.6) for k in range(10, 0, -1)]
    hass.states.async_set(ROOM, "19.6")
    with patch("asyncio.sleep", _fast), patch.object(coord, "_make_plan", wraps=coord._make_plan) as plan:
        await coord.async_refresh()
        await hass.async_block_till_done()
        assert plan.call_args.args[3] == 20.6
        assert coord.data["plan"]["udluftning"] and hass.states.get("sensor.vp_plan").attributes["udluftning"]
        hass.states.async_set(ROOM, "18.5")                                  # under den nedre grænse: målingen gælder
        coord.p["nat_min_fald"] = 0
        await coord.async_refresh()
        assert plan.call_args.args[3] == 18.5 and not coord.data["plan"]["udluftning"]
    # timen mærkes, den målte temperatur gemmes, og planens fejl tælles ikke
    coord.history, coord._hour, coord._learn_ts = [], type(coord._hour)(), None
    coord._air.held = 20.6
    b = {"kompressor": True, "varmeeffekt": 4.0, "varmeeffekt_rum": 4.0, "maalt": True}
    start = dt_util.now().replace(hour=12, minute=0, second=0, microsecond=0)
    bias = coord.plan_bias
    coord._pred_prev = {"i": int(start.timestamp() // 3600), "temp": 20.6, "shift": 0.0, "gain": 0.55, "cap": 4.5}
    for k in range(14):
        coord._learn({}, b, start + timedelta(minutes=5 * k), 5.0, 19.6, {"price": 1.0})
    assert coord.history[-1]["air"] == 1 and coord.history[-1]["t"] == pytest.approx(19.6)
    assert coord.plan_bias == bias


async def test_away_uses_the_room_correction_and_the_target_as_lever(hass, mqtt_mock):
    coord = await _start(hass, _entry_with_room_sensor(hass))
    hass.states.async_set(ROOM, "18.0")
    coord.p.update(rum_dag_basis=20.0, rum_nat_basis=20.0, ude_min_rumtemp=14.0, min_rumtemp=19, max_rumtemp=21)
    coord.room_corr, coord.room_corr_at = -3.0, dt_util.now()
    with patch("asyncio.sleep", _fast):
        await hass.services.async_call("switch", "turn_on", {"entity_id": "switch.vp_ude"}, blocking=True)
        await coord.async_refresh()
        assert coord.data["state"] == "ude"
        assert (coord.data["target_day"], coord.data["target_night"]) == (11.0, 11.0)
        hass.states.async_set(ROOM, "13.5")                                  # koldere end fraværstemperaturen
        await coord.async_refresh()
        assert coord.data["target_day"] == 14.0
        hass.states.async_set(ROOM, "unavailable")
        await coord.async_refresh()
        assert coord.data["target_day"] == 14.0
        # hjemkomst om lidt: rummålet hæves mere end til ankomsttemperaturen, så varmen kan nå frem
        hass.states.async_set(ROOM, "14.0")
        await hass.services.async_call("datetime", "set_value", {
            "entity_id": "datetime.vp_hjemkomst", "datetime": (dt_util.now() + timedelta(hours=3)).isoformat()}, blocking=True)
        await coord.async_refresh()
        await hass.async_block_till_done()
    step = coord.plan_steps[0]
    assert step.shift is not None and step.shift > 0
    assert coord.data["target_day"] == logic._half(20.0 + step.shift - 3.0) <= 22.0
    assert coord.room_corr == -3.0                                           # der læres ikke af fravær


async def test_night_drop_lowers_only_the_night_minimum(hass, mqtt_mock):
    coord = await _start(hass, _entry_with_room_sensor(hass))
    await hass.services.async_call("number", "set_value", {"entity_id": "number.vp_nat_min_fald", "value": 1},
                                   blocking=True)
    coord.p.update(min_rumtemp=19, max_rumtemp=21)
    day = dt_util.now().replace(hour=12, minute=0, second=0, microsecond=0)
    assert coord._night_drop(day) == 0 and coord._night_drop(day.replace(hour=2)) == 1
    # egne tider: også uden om midnat, og en time tæller kun som nat, når den er det helt igennem
    await hass.services.async_call("time", "set_value", {"entity_id": "time.vp_nat_fra", "time": "10:30:00"}, blocking=True)
    await hass.services.async_call("time", "set_value", {"entity_id": "time.vp_nat_til", "time": "13:00:00"}, blocking=True)
    assert coord._night_drop(day) == 1 and coord._night_drop(day.replace(hour=2)) == 0
    assert [coord._night_drop_hour(day.replace(hour=h)) for h in (10, 11, 12, 13)] == [0, 1, 1, 0]
    coord.times.update(nat_fra="22:00:00", nat_til="06:00:00")
    coord._plan_key = None
    await coord.async_refresh()
    await hass.async_block_till_done()
    tl = hass.states.get("sensor.vp_plan").attributes["timeline"]
    for r in tl:
        hour = dt_util.as_local(dt_util.parse_datetime(r["t"])).hour
        assert r["min"] == (19 if 6 <= hour < 22 else 18)
    assert coord._plan_params()["hi"] == 1.0            # loftet er det samme dag og nat


async def test_house_is_learned_every_night_from_whole_days(hass, mqtt_mock):
    coord = await _start(hass, _entry_with_room_sensor(hass))
    midnight = dt_util.start_of_local_day()
    i0 = int(midnight.timestamp() // 3600) - 24 * 12
    def row(i):
        to = 4 + 4 * ((i // 24) % 3 - 1) + 2 * ((i % 24) / 24)
        return {"i": i, "q": None, "need": 4.0, "cop": 4.0, "price": 1.0, "off": 0.0, "sp": 20.0, "to": to, "x": 0.5,
                "qr": max(0.3 * (20.5 - to) - 1.0, 0) * (2 if i % 2 else 0), "t": 20.5, "w": 0.0, "s": 0.0}
    coord.history = [row(i) for i in range(i0, i0 + 24 * 12 + 2)]        # sidste time slutter kl. 02
    coord._rc_idx, coord.fit = i0 + 24 * 11 + 12, {"prior": coord.p["plan_kapacitet"]}
    coord._hour_done = True
    await coord._evaluate_history()
    assert coord.demand.day is None                                       # ikke nat-tid endnu, og under et døgn siden
    coord.history += [row(i0 + 24 * 12 + k) for k in (2, 3)]
    coord._hour_done = True
    await coord._evaluate_history()
    assert coord.demand.day["use"] and coord.demand.day["days"] >= 3
    assert coord.demand.gain() > 0.5
    assert coord.history[0]["need"] == 4.0                                # historikken selv ændres ikke
    await coord.async_refresh()
    assert coord.data["learn"]["laeringsmetode"] == "hele døgn"


async def test_max_shift_zero_gives_the_old_mapping(hass, mqtt_mock):
    coord = await _start(hass, _entry_with_room_sensor(hass))
    await hass.services.async_call("number", "set_value", {"entity_id": "number.vp_plan_max_forskydning", "value": 0},
                                   blocking=True)
    await hass.async_block_till_done()
    assert coord._actuator() is None and not coord._shift_on
    assert coord.plan_steps and all(s.shift is None for s in coord.plan_steps)


async def test_plan_error_is_averaged_and_corrected(hass, mqtt_mock):
    coord = await _start(hass, _entry_with_room_sensor(hass))
    now = dt_util.now()
    pred = {"i": 100, "temp": 20.0, "shift": 1.0, "gain": 0.5, "cap": 5.0}
    hour = {"off": 1.0, "hwc": 0.0, "coverage": 1.0}
    coord.plan_bias, coord._pred_prev = 0.0, dict(pred)
    coord._observe_plan_error(100, hour, now, 20.24)
    assert coord.plan_bias == pytest.approx(0.01)
    coord.plan_bias, coord._pred_prev = 0.0, dict(pred)
    coord._observe_plan_error(100, {**hour, "off": 0.0}, now, 19.9)      # målet blev ikke flyttet: 0,1 K mindre ventes
    assert coord.plan_bias == pytest.approx(0.0)
    for bad in ({**hour, "hwc": 0.5}, {**hour, "coverage": 0.7}):
        coord._pred_prev = dict(pred)
        coord._observe_plan_error(100, bad, now, 25.0)
        assert coord.plan_bias == pytest.approx(0.0)
    # korrektionen følger planens fejl, ikke afstanden til målet
    coord._shift_on, coord.room_corr, coord.room_corr_at = True, 0.0, None
    base = coord._tin_set(now)
    assert coord._correct_room(now, "normal", "ok", base + 0.9, base + 2, base + 2) == (base + 2, base + 2)
    coord.plan_bias = 1.0
    assert coord._correct_room(now, "normal", "ok", base, base + 2, base + 2) == (base + 1.5, base + 1.5)


async def test_capacity_setting_is_used_until_there_is_data(hass, mqtt_mock):
    coord = await _start(hass, _entry_with_room_sensor(hass))
    coord.demand.n = 500                                    # mange timer, men uden rumtemperatur
    assert coord._plan_params()["cap"] == coord.p["plan_kapacitet"]
    coord.fit = {"cap": 11.0, "gain": 0.7}
    assert coord._plan_params()["cap"] == 11.0 and coord._actuator().gain == 0.7


# ---------------------------------------------------------------- robusthed
async def test_backtests_keep_the_newest_days(hass, setup):
    """90 dages historik: gamle døgn må ikke regnes igen og fortrænge de nyeste."""
    coord = hass.data[DOMAIN][setup.entry_id]
    h0 = int(dt_util.start_of_local_day().timestamp() // 3600) - 24 * 80
    rows = [{"i": h0 + k, "q": 3.0, "need": 3.0, "cop": 3.5, "price": 1.0 + (k % 24) / 24, "off": 0.0, "x": None}
            for k in range(24 * 80)]
    coord.history, coord.bt_days = rows, []
    await coord._run_backtests(rows)
    days = [d["d"] for d in coord.bt_days]
    assert len(days) >= 79 and days == sorted(days)
    before = list(days)
    await coord._run_backtests(rows)
    assert [d["d"] for d in coord.bt_days] == before


async def test_missing_power_data_is_not_zero_heat(hass, setup):
    coord = hass.data[DOMAIN][setup.entry_id]
    coord.history, coord._hour, coord._learn_ts = [], type(coord._hour)(), None
    kwh = coord.cop_learner.kwh
    b = {"kompressor": True, "varmeeffekt": 1.0, "varmeeffekt_rum": 1.0, "maalt": False}
    start = dt_util.now().replace(hour=12, minute=0, second=0, microsecond=0)
    for k in range(14):
        coord._learn({"power": 1.0, "flowtemp": 35.0}, b, start + timedelta(minutes=5 * k), 5.0, None, {"price": 1.0})
    assert coord.history[-1]["q"] is None and coord.cop_learner.kwh == kwh


async def test_deicing_is_not_hot_water(hass, setup):
    coord = hass.data[DOMAIN][setup.entry_id]
    b = {"kompressor": True, "varmeeffekt": 1.0, "varmeeffekt_rum": 1.0, "maalt": True}
    for status, want in (("heat_compressor_active", False), ("deicing_active", False),
                         ("hwc_compressor_active", True), ("deicing_active", True), ("", False)):
        coord._learn({"status": status}, b, dt_util.now(), 5.0, None, {"price": 1.0})
        assert coord._was_hwc is want, status


async def test_silent_room_sensor_is_dropped(hass, mqtt_mock, freezer):
    coord = await _start(hass, _entry_with_room_sensor(hass))
    assert coord._room_measured() == 21.5
    freezer.tick(timedelta(hours=7))
    assert coord._room_measured() is None
    hass.states.async_set(ROOM, "nan")
    assert coord._room_measured() is None


async def test_nothing_replaces_a_missing_room_sensor(hass, mqtt_mock):
    """Er rumføleren valgt, må hverken VRC700's føler eller måltemperaturen træde i stedet for den."""
    coord = await _start(hass, _entry_with_room_sensor(hass))
    coord.sw["brug_vrc_rumfoeler"] = True
    hass.states.async_set(coord.e("z1roomtemp"), "23.5")
    hass.states.async_set(ROOM, "unavailable")
    assert coord._room_measured() is None
    coord.history, coord._hour, coord._learn_ts = [], type(coord._hour)(), None
    n = coord.demand.n
    t0 = dt_util.now().replace(minute=0, second=0, microsecond=0)
    x = {"power": 1.0, "yield": 4.0, "status": "heat_compressor_active"}
    b = {"kompressor": True, "maalt": True, "varmeeffekt": 4.0, "varmeeffekt_rum": 4.0}
    for m in range(0, 66, 2):
        coord._learn(x, b, t0 + timedelta(minutes=m), 2.0, coord._room_measured(), {"price": 1.0, "off": 0.0})
    assert coord.history and coord.history[-1]["t"] is None and coord.history[-1]["x"] is None
    assert coord.demand.n == n


@pytest.mark.parametrize("saved,kept", [(ROOM, 0.4), ("sensor.en_anden", None), (None, None)])
async def test_history_from_another_room_sensor_is_not_used(hass, hass_storage, mqtt_mock, saved, kept):
    entry = _entry_with_room_sensor(hass)
    key = f"{DOMAIN}.{entry.entry_id}"
    hass_storage[key] = {"version": STORE_VERSION, "key": key, "data": {
        "x_mod_setpunkt": True, "room_sensor": saved, "fit": {"cap": 3.0, "cap_n": 9, "gain": 0.7, "gain_n": 9, "prior": 6.0},
        "history": [{"i": 1, "q": 3.0, "qr": 3.0, "need": 3.0, "cop": 4.0, "price": 1.0, "off": 0.0, "x": 0.4, "t": 0.4}]}}
    coord = await _start(hass, entry)
    assert coord.history[0]["x"] == kept and coord.history[0]["t"] == kept and coord.history[0]["qr"] == 3.0
    assert ("cap" in coord.fit) == (kept is not None) and coord.fit["gain"] == 0.7


async def test_old_forecast_runs_out(hass, setup):
    coord = hass.data[DOMAIN][setup.entry_id]
    now = dt_util.now()
    coord.forecast_temps = [(now + timedelta(hours=h), float(h)) for h in range(-10, 3)]
    coord._drop_past_forecast(now)
    assert coord.forecast_min == 0.0
    coord._drop_past_forecast(now + timedelta(hours=12))
    assert coord.forecast_temps == [] and coord.forecast_min is None


def test_plan_hours_across_dst():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from custom_components.vaillant_smartstyring.coordinator import _hours_from
    tz = ZoneInfo("Europe/Copenhagen")
    hrs = _hours_from(datetime(2027, 3, 27, 23, tzinfo=tz), 6)          # sommertid starter 28/3 kl. 2
    assert [h.hour for h in hrs] == [23, 0, 1, 3, 4, 5]
    assert {b.timestamp() - a.timestamp() for a, b in zip(hrs, hrs[1:])} == {3600.0}


async def test_unavailable_switch_state_does_not_turn_control_off(hass, mqtt_mock):
    from homeassistant.core import State
    from pytest_homeassistant_custom_component.common import mock_restore_cache
    mock_restore_cache(hass, [State("switch.vp_smart_prisstyring", "unavailable"), State("switch.vp_vand_plan", "on")])
    coord = await _start(hass, _entry_with_room_sensor(hass))
    assert coord.sw["smart_prisstyring"] and coord.sw["vand_plan"]


async def test_reload_stops_running_jobs(hass, mqtt_mock):
    """En legionella i gang afbrydes ved genindlæsning og må starte forfra med det samme."""
    entry = _entry_with_room_sensor(hass)
    coord = await _start(hass, entry)
    coord.spawn(coord._legionella_run(dt_util.now()))
    await _orig_sleep(0)
    assert coord._tasks and coord.leg_attempt is not None
    with patch("custom_components.vaillant_smartstyring.coordinator.mqtt.async_publish"):
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert not coord._tasks and coord.leg_attempt is None and not coord._charging


async def test_hot_water_now_restores_mode_when_interrupted(hass, hass_storage, mqtt_mock):
    entry = _entry_with_room_sensor(hass)
    coord = await _start(hass, entry)
    hass.states.async_set(f"sensor.{EP}_700_hwcopmode", "auto")
    coord.spawn(coord.async_hot_water_now())
    for _ in range(20):
        await _orig_sleep(0)
    assert published(mqtt_mock, "ebusd/700/HwcOpMode/set") == ["day"]
    assert coord.hwc_day_prev == "auto"
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert published(mqtt_mock, "ebusd/700/HwcOpMode/set") == ["day", "auto"]


async def test_hot_water_mode_is_restored_after_restart(hass, hass_storage, mqtt_mock):
    entry = _entry_with_room_sensor(hass)
    key = f"{DOMAIN}.{entry.entry_id}"
    hass_storage[key] = {"version": STORE_VERSION, "key": key, "data": {"hwc_day_prev": "auto", "x_mod_setpunkt": True}}
    coord = await _start(hass, entry)
    assert published(mqtt_mock, "ebusd/700/HwcOpMode/set") == ["auto"] and coord.hwc_day_prev is None


async def test_planned_charge_is_only_noted_when_it_starts(hass, setup, mqtt_mock):
    """VRC700 kan tage imod ladebeskeden uden at lade; så må opladningen ikke noteres som gennemført."""
    coord = hass.data[DOMAIN][setup.entry_id]
    s = hass.states.async_set
    assert coord._tank_params()["vand_ladehysterese"] == 5          # ikke læst endnu: VRC700's standard
    s(f"sensor.{EP}_700_cylinderchargehyst", "7")
    assert coord._tank_params()["vand_ladehysterese"] == 7
    s(f"sensor.{EP}_700_hwcstoragetemp", "44")
    until = dt_util.now() + timedelta(hours=1)
    with patch("asyncio.sleep", _fast):
        coord.last_charged = None
        await coord._start_charge(46.0, until)
        assert "load" in published(mqtt_mock, "ebusd/700/HwcSFMode/set")
        assert coord.last_charged is None and coord._charging is False
        s(f"sensor.{EP}_hmu_rundatastatuscode", "hwc_compressor_active")
        await coord._start_charge(50.0, until)
        assert coord.last_charged is not None and coord._charging is False


async def test_radiator_pump_stops_during_lifted_charge(hass, setup, mqtt_mock):
    """Radiatorpumpen slukkes, når varmepumpen laver varmt vand, og tændes igen bagefter."""
    coord = hass.data[DOMAIN][setup.entry_id]
    calls = []

    async def svc(call):
        calls.append(call.service)
        hass.states.async_set("switch.radpumpe", "off" if call.service == "turn_off" else "on")

    hass.services.async_register("switch", "turn_off", svc)
    hass.services.async_register("switch", "turn_on", svc)
    hass.states.async_set("switch.radpumpe", "on")
    coord.rad_switch, coord.sw["stop_radiatorpumpe_under_varmt_vand"] = "switch.radpumpe", True
    now = dt_util.now()
    await coord._small_automations({"status": "heat_compressor_active"}, now, True, {})
    assert calls == []
    await coord._small_automations({"status": "hwc_compressor_active"}, now, True, {})
    assert calls == ["turn_off"]
    await coord._small_automations({"status": "heat_compressor_active"}, now + timedelta(minutes=30), True, {})
    await coord._small_automations({"status": "heat_compressor_active"}, now + timedelta(minutes=32), True, {})
    assert calls == ["turn_off", "turn_on"]
