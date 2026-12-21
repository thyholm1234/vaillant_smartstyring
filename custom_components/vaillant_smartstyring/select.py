from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import callback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import DOMAIN, EBUSD_ONLY_SELECTS, LOCAL_SELECTS, VRC_SELECTS
from .entity import VaillantEntity


async def async_setup_entry(hass, entry, async_add_entities):
    c = hass.data[DOMAIN][entry.entry_id]
    if c.nibe:      # ingen VRC700-parametre/tidsprogrammer på NIBE
        async_add_entities([VLocalSelect(c, *v) for v in LOCAL_SELECTS if v[0] not in EBUSD_ONLY_SELECTS])
        return
    async_add_entities([VVrcSelect(c, *v) for v in VRC_SELECTS] + [VLocalSelect(c, *v) for v in LOCAL_SELECTS])


class VVrcSelect(VaillantEntity, SelectEntity):
    _ent_domain = "select"
    """Spejler en VRC700-parameter direkte (læser ebusd-sensoren, skriver via MQTT) – ingen synk-automation nødvendig."""

    def __init__(self, coordinator, key, name, param, options) -> None:
        super().__init__(coordinator, f"sel_{key}", name, f"vp_{key}")
        self._param = param
        self._attr_options = options
        self._pending: str | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        from homeassistant.helpers.event import async_track_state_change_event
        self.async_on_remove(async_track_state_change_event(
            self.hass, [self.coordinator.e(self._param.lower())], self._clear_and_write))

    @callback
    def _clear_and_write(self, _event=None) -> None:
        self._pending = None
        self.async_write_ha_state()

    @property
    def current_option(self) -> str | None:
        if self._pending:
            return self._pending
        v = self.coordinator.vrc_state(self._param)
        return v if v in self._attr_options else None

    async def async_select_option(self, option: str) -> None:
        self._pending = option
        self.async_write_ha_state()
        if self.coordinator.hass.states.is_state(self.coordinator.signal_entity, "on"):
            await self.coordinator.async_set_vrc(self._param, option)


class VLocalSelect(VaillantEntity, SelectEntity, RestoreEntity):
    _ent_domain = "select"
    def __init__(self, coordinator, key, name, options, _default) -> None:
        super().__init__(coordinator, f"lsel_{key}", name, f"vp_{key}")
        self._k = key
        self._attr_options = options

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None and last.state in self._attr_options:
            self.coordinator.sel[self._k] = last.state
        if self._k == "parameter":
            self.hass.async_create_task(self.coordinator.async_parameter_load())
        elif self._k in ("tp_program", "tp_dag"):
            self.hass.async_create_task(self.coordinator.async_tp_load())

    @property
    def current_option(self) -> str:
        return self.coordinator.sel[self._k]

    async def async_select_option(self, option: str) -> None:
        self.coordinator.sel[self._k] = option
        self.async_write_ha_state()
        if self._k == "parameter":
            await self.coordinator.async_parameter_load()
        elif self._k in ("tp_program", "tp_dag"):
            await self.coordinator.async_tp_load()
            if self._k == "tp_program":
                await self.coordinator.async_week_load()
        else:
            await self.coordinator.async_refresh()
