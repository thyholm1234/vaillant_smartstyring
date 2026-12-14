from __future__ import annotations

from homeassistant.components.text import TextEntity
from homeassistant.helpers.restore_state import RestoreEntity

from .const import DOMAIN, TEXTS
from .entity import VaillantEntity


async def async_setup_entry(hass, entry, async_add_entities):
    c = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(VText(c, *t) for t in TEXTS)


class VText(VaillantEntity, TextEntity, RestoreEntity):
    _ent_domain = "text"
    def __init__(self, coordinator, key, name, maxlen, _default) -> None:
        super().__init__(coordinator, f"txt_{key}", name, f"vp_{key}")
        self._k = key
        self._attr_native_max = maxlen

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None and last.state not in ("unknown", "unavailable"):
            self.coordinator.texts[self._k] = last.state

    @property
    def native_value(self) -> str:
        return self.coordinator.texts[self._k]

    async def async_set_value(self, value: str) -> None:
        self.coordinator.texts[self._k] = value
        self.async_write_ha_state()
        await self.coordinator.async_refresh()
