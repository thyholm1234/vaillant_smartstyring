from __future__ import annotations

from homeassistant.components.button import ButtonEntity

from .const import DOMAIN
from .entity import VaillantEntity

# key, navn, ikon, coordinator-metode (kører i baggrunden, som tjenesterne)
BUTTONS = [
    ("varmt_vand_nu", "VP varmt vand nu", "mdi:water-boiler", "async_hot_water_now"),
    ("genoptag", "VP genoptag", "mdi:play", "async_resume"),
    ("stop_saerfunktion", "VP stop særfunktion", "mdi:stop", "async_stop_special"),
    ("hent_alt", "VP hent alt", "mdi:refresh", None),
    ("jeg_er_hjemme", "VP jeg er hjemme", "mdi:home-import-outline", "async_home_now"),
]


async def async_setup_entry(hass, entry, async_add_entities):
    c = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(VButton(c, *b) for b in BUTTONS)


class VButton(VaillantEntity, ButtonEntity):
    _ent_domain = "button"

    def __init__(self, coordinator, key, name, icon, method) -> None:
        super().__init__(coordinator, f"btn_{key}", name, f"vp_{key}")
        self._attr_icon, self._method = icon, method

    async def async_press(self) -> None:
        c = self.coordinator
        if self._method is None:
            from .poll_lists import POLL_ALL
            self.hass.async_create_task(c.async_poll(POLL_ALL))
        else:
            self.hass.async_create_task(getattr(c, self._method)())
