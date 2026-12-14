from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity

from .const import DOMAIN
from .entity import VaillantEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([VCompressor(hass.data[DOMAIN][entry.entry_id])])


class VCompressor(VaillantEntity, BinarySensorEntity):
    _ent_domain = "binary_sensor"
    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "kompressor", "VP kompressor kører")

    @property
    def is_on(self):
        b = (self.coordinator.data or {}).get("basic")
        return None if not b else b["kompressor"]
