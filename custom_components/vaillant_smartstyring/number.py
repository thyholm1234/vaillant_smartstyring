from __future__ import annotations

from math import isfinite

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.helpers.restore_state import RestoreEntity

from homeassistant.util import dt as dt_util

from .const import DOMAIN, EBUSD_ONLY_NUMBERS, NIBE_ONLY_NUMBERS, NUMBERS
from .entity import VaillantEntity
from .logic import CORR_LIMITS, CORR_STEP


async def async_setup_entry(hass, entry, async_add_entities):
    c = hass.data[DOMAIN][entry.entry_id]
    skip = EBUSD_ONLY_NUMBERS if c.nibe else NIBE_ONLY_NUMBERS
    async_add_entities(VNumber(c, *n) for n in NUMBERS if n[0] not in skip)
    if not c.nibe:
        async_add_entities([VRoomCorrection(c)])


class VRoomCorrection(VaillantEntity, NumberEntity):
    """Den lærte rumkorrektion; kan sættes som udgangspunkt, hvorefter selvjusteringen arbejder videre."""
    _ent_domain = "number"
    _attr_mode = NumberMode.BOX
    _attr_native_min_value, _attr_native_max_value = CORR_LIMITS
    _attr_native_step, _attr_native_unit_of_measurement = CORR_STEP, "K"

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "num_rum_korrektion", "VP rum korrektion indstil", "vp_rum_korrektion")

    @property
    def native_value(self) -> float:
        return self.coordinator.room_corr

    async def async_set_native_value(self, value: float) -> None:
        c = self.coordinator
        c.room_corr, c.room_corr_at = value, dt_util.now()     # næste automatiske trin tidligst om 2 timer
        await c._save()
        self.async_write_ha_state()
        await c.async_refresh()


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
                val = float(last.state)
            except ValueError:
                return
            if isfinite(val):
                self.coordinator.p[self._k] = val
                self.coordinator._seed.pop(self._k, None)   # brugerens egen basis bevares

    @property
    def native_value(self) -> float:
        return self.coordinator.p[self._k]

    async def async_set_native_value(self, value: float) -> None:
        self.coordinator.p[self._k] = value
        self.async_write_ha_state()
        await self.coordinator.async_refresh()
