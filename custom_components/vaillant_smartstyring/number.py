from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.helpers.restore_state import RestoreEntity

from .const import DOMAIN, NIBE_ONLY_NUMBERS, NUMBERS
from .entity import VaillantEntity


async def async_setup_entry(hass, entry, async_add_entities):
    c = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(VNumber(c, *n) for n in NUMBERS if c.nibe or n[0] not in NIBE_ONLY_NUMBERS)


class VNumber(VaillantEntity, NumberEntity, RestoreEntity):
    _ent_domain = "number"
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator, key, name, lo, hi, step, unit, _default) -> None:
        super().__init__(coordinator, f"num_{key}", name, f"vp_{key}")
        self._k = key
        self._attr_native_min_value, self._attr_native_max_value = lo, hi
        self._attr_native_step, self._attr_native_unit_of_measurement = step, unit

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (last := await self.async_get_last_state()) is not None:
            try:
                self.coordinator.p[self._k] = float(last.state)
                self.coordinator._seed.pop(self._k, None)   # brugerens egen basis bevares
            except ValueError:
                pass

    @property
    def native_value(self) -> float:
        return self.coordinator.p[self._k]

    async def async_set_native_value(self, value: float) -> None:
        self.coordinator.p[self._k] = value
        self.async_write_ha_state()
        await self.coordinator.async_refresh()
