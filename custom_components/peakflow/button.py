"""Button: Sync now. Needs the meter switched on and in range."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import PeakFlowConfigEntry
from .entity import PeakFlowEntity

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PeakFlowConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    c = entry.runtime_data
    async_add_entities([SyncNowButton(c, "sync_now")])


class _MeterButton(PeakFlowEntity, ButtonEntity):
    @property
    def available(self) -> bool:
        # The meter only talks while it is switched on.
        return self.coordinator.data.connected or self.coordinator.data.in_range


class SyncNowButton(_MeterButton):
    async def async_press(self) -> None:
        await self.coordinator.async_sync_now()

