from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import slugify

from .const import DOMAIN
from .coordinator import VaillantCoordinator


class VaillantEntity(CoordinatorEntity[VaillantCoordinator]):
    _attr_has_entity_name = False
    _ent_domain = "sensor"  # sættes af hver platform

    def __init__(self, coordinator: VaillantCoordinator, key: str, name: str, object_id: str | None = None) -> None:
        super().__init__(coordinator)
        self._attr_name = name
        # Fast entity_id (vp_…) uafhængigt af enhedsnavn, så dashboards og automationer er portable
        self.entity_id = f"{self._ent_domain}.{object_id or slugify(name)}"
        self._attr_unique_id = f"{coordinator.entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.entry.entry_id)}, name="Vaillant smartstyring",
            manufacturer="Vaillant", model="VRC700 / ebusd")
