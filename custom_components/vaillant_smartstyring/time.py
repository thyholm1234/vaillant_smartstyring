from __future__ import annotations

from datetime import time

from homeassistant.components.time import TimeEntity
from homeassistant.helpers.restore_state import RestoreEntity

from .const import DOMAIN, TIMES
from .entity import VaillantEntity


async def async_setup_entry(hass, entry, async_add_entities):
    c = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(VTime(c, k, n) for k, n, _d in TIMES)


class VTime(VaillantEntity, TimeEntity, RestoreEntity):
    _ent_domain = "time"
    def __init__(self, coordinator, key, name) -> None:
        super().__init__(coordinator, f"time_{key}", name, f"vp_{key}")
        self._k = key

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None and last.state not in ("unknown", "unavailable"):
            self.coordinator.times[self._k] = last.state

    @property
    def native_value(self) -> time:
        return time.fromisoformat(self.coordinator.times[self._k])

    async def async_set_value(self, value: time) -> None:
        self.coordinator.times[self._k] = value.strftime("%H:%M:%S")
        self.async_write_ha_state()
        await self.coordinator.async_refresh()
