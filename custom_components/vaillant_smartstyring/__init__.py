"""Vaillant smartstyring: prisstyring af Vaillant-varmepumpe (VRC700 via ebusd)."""
from __future__ import annotations

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .const import DOMAIN, PLATFORMS

SERVICES = ("pause", "resume", "quick_veto", "stop_special_modes", "hot_water_now", "week_copy", "poll_all",
            "parameter_load", "parameter_write", "schedule_load", "schedule_save", "week_load", "week_save",
            "reload_schedules", "scop_reset", "learning_reset", "home_now", "set_legionella_done")
from .coordinator import VaillantCoordinator


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    coord = VaillantCoordinator(hass, entry)
    await coord.async_setup()
    # indstillinger (fx rumføler) læses kun ved opstart: genindlæs, når de ændres
    entry.async_on_unload(entry.add_update_listener(_options_updated))
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coord
    started = dt_util.utcnow()          # før de nye entiteter skriver tilstand
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coord.import_legacy()
    if coord.fresh_for_history:         # første start: fortsæt tællere fra det gamle setups historik
        await coord.async_import_history(started)
    await coord.async_config_entry_first_refresh()

    def _all() -> list[VaillantCoordinator]:
        return list(hass.data[DOMAIN].values())

    def simple(method: str):
        async def handler(call: ServiceCall) -> None:
            for c in _all():
                await getattr(c, method)()
        return handler

    async def pause(call: ServiceCall) -> None:
        for c in _all():
            await c.async_pause(call.data["hours"])

    async def veto(call: ServiceCall) -> None:
        for c in _all():
            await c.async_quick_veto(call.data.get("temperature"))

    async def legionella_done(call: ServiceCall) -> None:
        for c in _all():
            await c.async_set_legionella_done(call.data.get("when"))

    async def week_copy(call: ServiceCall) -> None:
        for c in _all():
            await c.async_week_copy(call.data["to"])

    async def poll_all(call: ServiceCall) -> None:
        from .poll_lists import POLL_ALL
        for c in _all():
            hass.async_create_task(c.async_poll(POLL_ALL))

    def background(method: str):  # lange operationer køres i baggrunden
        async def handler(call: ServiceCall) -> None:
            for c in _all():
                hass.async_create_task(getattr(c, method)())
        return handler

    if not hass.services.has_service(DOMAIN, "pause"):
        reg = hass.services.async_register
        reg(DOMAIN, "pause", pause, vol.Schema({vol.Optional("hours", default=3): vol.All(vol.Coerce(float), vol.Range(min=0.25, max=72))}))
        reg(DOMAIN, "quick_veto", veto, vol.Schema({vol.Optional("temperature"): vol.Coerce(float)}))
        reg(DOMAIN, "week_copy", week_copy, vol.Schema({vol.Optional("to", default="hverdage"): vol.In(["hverdage", "alle"])}))
        reg(DOMAIN, "poll_all", poll_all)
        reg(DOMAIN, "resume", simple("async_resume"))
        reg(DOMAIN, "stop_special_modes", simple("async_stop_special"))
        reg(DOMAIN, "hot_water_now", background("async_hot_water_now"))
        reg(DOMAIN, "home_now", background("async_home_now"))
        reg(DOMAIN, "set_legionella_done", legionella_done, vol.Schema({vol.Optional("when"): cv.datetime}))
        for name, m in (("parameter_load", "async_parameter_load"), ("parameter_write", "async_parameter_write"),
                        ("schedule_load", "async_tp_load"), ("schedule_save", "async_tp_save"),
                        ("week_load", "async_week_load"), ("week_save", "async_week_save"),
                        ("reload_schedules", "async_reload_schedules"), ("scop_reset", "async_scop_reset"),
                        ("learning_reset", "async_learning_reset")):
            reg(DOMAIN, name, background(m))
    return True


async def _options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        coord: VaillantCoordinator = hass.data[DOMAIN].pop(entry.entry_id)
        await coord.async_shutdown()
        if not hass.data[DOMAIN]:
            for s in SERVICES:
                hass.services.async_remove(DOMAIN, s)
    return ok
