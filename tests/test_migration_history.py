"""Migrering: tællere fortsætter fra det gamle setups historik i recorderen."""
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

from custom_components.vaillant_smartstyring.const import DEFAULTS, DOMAIN
from tests.test_integration import _ebus, _fast, _prices


@pytest.fixture(autouse=True)
def _auto_enable(recorder_mock, enable_custom_integrations):
    """Recorderen skal startes før hass-fixturen (overstyrer conftest)."""
    yield


async def test_counters_continue_from_old_history(recorder_mock, hass, mqtt_mock):
    _prices(hass)
    _ebus(hass)
    s = hass.states.async_set
    s("sensor.vp_elforbrug_malt", "1234.5", {"unit_of_measurement": "kWh"})
    s("sensor.vp_varme_malt", "4000", {"unit_of_measurement": "kWh"})
    s("sensor.vp_varme_malt", "4010", {"unit_of_measurement": "kWh"})
    s("sensor.vp_el_i_dag", "7.5", {"unit_of_measurement": "kWh"})
    s("sensor.vp_omkostning_ar", "unavailable")
    await async_wait_recording_done(hass)
    for e in ("sensor.vp_elforbrug_malt", "sensor.vp_varme_malt", "sensor.vp_el_i_dag", "sensor.vp_omkostning_ar"):
        hass.states.async_remove(e)              # de gamle hjælpere er slettet
    await async_wait_recording_done(hass)

    entry = MockConfigEntry(domain=DOMAIN, data={**DEFAULTS, "poll_ebusd": False})
    entry.add_to_hass(hass)
    with patch("asyncio.sleep", _fast):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    coord = hass.data[DOMAIN][entry.entry_id]
    assert coord.integrators["elforbrug_malt"].total == pytest.approx(1234.5, abs=0.01)
    assert float(hass.states.get("sensor.vp_el_i_dag").state) == pytest.approx(7.5, abs=0.01)
    assert float(hass.states.get("sensor.vp_elforbrug_malt").state) == pytest.approx(1234.5, abs=0.01)
    assert coord.windows["varme_24_t"].change() == pytest.approx(10, abs=0.01)
    assert hass.states.get("sensor.vp_omkostning_ar").state in ("0.0", "0")   # intet tal at overtage
    await hass.config_entries.async_unload(entry.entry_id)
