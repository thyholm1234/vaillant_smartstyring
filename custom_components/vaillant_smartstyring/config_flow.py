"""Opsætning af Vaillant smartstyring."""
from __future__ import annotations

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow

from .const import (CONF_CIRCUIT, CONF_ENTITY_PREFIX, CONF_MQTT_PREFIX, CONF_PRICE,
                    CONF_TOMORROW, CONF_WEATHER, DEFAULTS, DOMAIN, CONF_FORECAST, CONF_INSTALL,
                    CONF_POLL, CONF_RAD_POWER, CONF_RAD_SWITCH, CONF_ROOM_SENSOR, CONF_BACKEND, BACKENDS,
                    CONF_NIBE_DEVICE, CONF_NIBE_ENERGY, CONF_SOLAR_COLLECTOR, CONF_SOLAR_TANK, NIBE_DEFAULTS)


def _schema(d: dict) -> vol.Schema:
    return vol.Schema({
        vol.Required(CONF_BACKEND, default=d.get(CONF_BACKEND, "ebusd")): vol.In(BACKENDS),
        vol.Required(CONF_MQTT_PREFIX, default=d[CONF_MQTT_PREFIX]): str,
        vol.Required(CONF_CIRCUIT, default=d[CONF_CIRCUIT]): str,
        vol.Required(CONF_ENTITY_PREFIX, default=d[CONF_ENTITY_PREFIX]): str,
        vol.Required(CONF_PRICE, default=d[CONF_PRICE]): str,
        vol.Required(CONF_TOMORROW, default=d[CONF_TOMORROW]): str,
        vol.Optional(CONF_WEATHER, default=d[CONF_WEATHER]): str,
        vol.Optional(CONF_FORECAST, default=d[CONF_FORECAST]): str,
        vol.Optional(CONF_RAD_SWITCH, default=d[CONF_RAD_SWITCH]): str,
        vol.Optional(CONF_RAD_POWER, default=d[CONF_RAD_POWER]): str,
        vol.Optional(CONF_INSTALL, default=d[CONF_INSTALL]): str,
        vol.Optional(CONF_ROOM_SENSOR, default=d[CONF_ROOM_SENSOR]): str,
        vol.Required(CONF_POLL, default=d[CONF_POLL]): bool,
        vol.Optional(CONF_NIBE_DEVICE, default=d.get(CONF_NIBE_DEVICE, "")): str,
        vol.Optional(CONF_NIBE_ENERGY, default=d.get(CONF_NIBE_ENERGY, "")): str,
        vol.Optional(CONF_SOLAR_COLLECTOR, default=d.get(CONF_SOLAR_COLLECTOR, "")): str,
        vol.Optional(CONF_SOLAR_TANK, default=d.get(CONF_SOLAR_TANK, "")): str,
    })


class VaillantFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None) -> ConfigFlowResult:
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        errors = {}
        if user_input is not None:
            if not self.hass.states.get(user_input[CONF_PRICE]):
                errors[CONF_PRICE] = "price_missing"
            elif user_input.get(CONF_BACKEND) == "nibe":
                dev = user_input.get(CONF_NIBE_DEVICE) or NIBE_DEFAULTS[CONF_NIBE_DEVICE]
                if not self.hass.states.get(f"number.{dev}_offset"):
                    errors[CONF_NIBE_DEVICE] = "nibe_missing"
                else:
                    return self.async_create_entry(title="NIBE varmepumpe", data=user_input)
            elif not self.hass.states.get(f"binary_sensor.{user_input[CONF_ENTITY_PREFIX]}_global_signal"):
                errors[CONF_ENTITY_PREFIX] = "ebusd_missing"
            else:
                return self.async_create_entry(title="Vaillant varmepumpe", data=user_input)
        return self.async_show_form(step_id="user", data_schema=_schema(user_input or DEFAULTS), errors=errors)

    @staticmethod
    def async_get_options_flow(entry):
        return VaillantOptions()


class VaillantOptions(OptionsFlow):
    async def async_step_init(self, user_input=None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        cur = {**DEFAULTS, **self.config_entry.data, **self.config_entry.options}
        return self.async_show_form(step_id="init", data_schema=_schema(cur))
