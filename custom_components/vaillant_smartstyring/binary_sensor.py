from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorEntity

from .const import DOMAIN
from .entity import VaillantEntity

# NIBE: samme entity_id'er som det tidligere NIBE-hjælpersetup (sektion, nøgle, navn, object_id)
NIBE_BINARY = [
    ("nibe", "afrimning", "VP afrimning", None),
    ("nibe", "ventil_varmt_vand", "VP ventil varmt vand", None),
    ("nibe", "varmt_vand_engangshaevning", "VP varmt vand engangshævning", "vp_varmt_vand_engangshaevning"),
    ("nibe", "dagperiode", "VP dagperiode", None),
]
SOLAR_BINARY = [("solar", "aktiv", "VP solvarme aktiv", "vp_solvarme_aktiv")]


async def async_setup_entry(hass, entry, async_add_entities):
    c = hass.data[DOMAIN][entry.entry_id]
    ents: list = [VCompressor(c)]
    extra = (NIBE_BINARY if c.nibe else []) + (SOLAR_BINARY if c.solar_collector else [])
    ents += [VFlag(c, *b) for b in extra]
    async_add_entities(ents)


class VCompressor(VaillantEntity, BinarySensorEntity):
    _ent_domain = "binary_sensor"
    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "kompressor", "VP kompressor kører")

    @property
    def is_on(self):
        b = (self.coordinator.data or {}).get("basic")
        return None if not b else b["kompressor"]


class VFlag(VaillantEntity, BinarySensorEntity):
    _ent_domain = "binary_sensor"

    def __init__(self, coordinator, section, key, name, object_id) -> None:
        super().__init__(coordinator, f"b_{key}", name, object_id)
        self._sec, self._key = section, key

    @property
    def is_on(self):
        v = ((self.coordinator.data or {}).get(self._sec) or {}).get(self._key)
        return None if v is None else bool(v)
