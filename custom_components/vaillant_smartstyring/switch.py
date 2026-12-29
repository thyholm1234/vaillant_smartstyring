from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.helpers.restore_state import RestoreEntity

from .const import DOMAIN, EBUSD_ONLY_SWITCHES, NIBE_ONLY_SWITCHES, SWITCHES
from .entity import VaillantEntity


async def async_setup_entry(hass, entry, async_add_entities):
    c = hass.data[DOMAIN][entry.entry_id]
    skip = EBUSD_ONLY_SWITCHES if c.nibe else NIBE_ONLY_SWITCHES
    async_add_entities(VSwitch(c, k, n) for k, n, _d in SWITCHES if k not in skip)


class VSwitch(VaillantEntity, SwitchEntity, RestoreEntity):
    _ent_domain = "switch"
    def __init__(self, coordinator, key, name) -> None:
        super().__init__(coordinator, f"sw_{key}", name, f"vp_{key}")
        self._k = key

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # 'unavailable' (fx efter et afbrudt stop) må ikke slå styringen fra
        if (last := await self.async_get_last_state()) is not None and last.state in ("on", "off"):
            self.coordinator.sw[self._k] = last.state == "on"

    @property
    def is_on(self) -> bool:
        return self.coordinator.sw[self._k]

    async def async_turn_on(self, **kwargs) -> None:
        self.coordinator.sw[self._k] = True
        await self.coordinator.async_refresh()

    async def async_turn_off(self, **kwargs) -> None:
        self.coordinator.sw[self._k] = False
        await self.coordinator.async_refresh()
