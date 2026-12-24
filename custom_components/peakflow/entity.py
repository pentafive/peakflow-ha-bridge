"""Shared entity base for a meter's entities."""

from __future__ import annotations

from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import PeakFlowCoordinator


class PeakFlowEntity(CoordinatorEntity[PeakFlowCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, coordinator: PeakFlowCoordinator, key: str) -> None:
        super().__init__(coordinator)
        info = coordinator.driver.info
        self._attr_translation_key = key
        self._attr_unique_id = f"{coordinator.address}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.address)},
            connections={(CONNECTION_BLUETOOTH, coordinator.address)},
            name=coordinator.entry.title,
            manufacturer=info.manufacturer,
            model=info.model,
        )
