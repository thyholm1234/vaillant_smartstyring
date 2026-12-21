"""Dato og klokkeslæt (fx hjemkomst efter fravær). Værdien ligger i koordinatoren og gemmes der."""
from __future__ import annotations

from datetime import datetime

from homeassistant.components.datetime import DateTimeEntity
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .const import DATETIMES, DOMAIN
from .entity import VaillantEntity


async def async_setup_entry(hass, entry, async_add_entities):
    c = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(VDateTime(c, k, n) for k, n in DATETIMES)


class VDateTime(VaillantEntity, DateTimeEntity, RestoreEntity):
    _ent_domain = "datetime"

    def __init__(self, coordinator, key, name) -> None:
        super().__init__(coordinator, f"dt_{key}", name, f"vp_{key}")
        self._k = key
        self._attr_icon = "mdi:home-clock"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # koordinatorens gemte værdi vinder; ellers den sidste kendte tilstand
        if self.coordinator.datetimes.get(self._k) is None and (last := await self.async_get_last_state()) is not None:
            v = dt_util.parse_datetime(last.state) if last.state not in ("unknown", "unavailable") else None
            if v is not None:
                self.coordinator.datetimes[self._k] = dt_util.as_utc(v)

    @property
    def native_value(self) -> datetime | None:
        return self.coordinator.datetimes.get(self._k)

    async def async_set_value(self, value: datetime) -> None:
        await self.coordinator.async_set_datetime(self._k, dt_util.as_utc(value))
