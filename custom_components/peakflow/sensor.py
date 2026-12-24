"""Sensors.

A meter shows the last reading taken on it, whoever blew it. A person shows their own
latest reading, personal best and zone, from their readings on every meter.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfVolume,
    UnitOfVolumeFlowRate,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import PeakFlowConfigEntry
from .const import CONF_KIND, DOMAIN, KIND_PERSON, ZONES
from .coordinator import PeakFlowCoordinator
from .entity import PeakFlowEntity
from .hub import Person

PARALLEL_UPDATES = 0

_PEF = {
    "device_class": SensorDeviceClass.VOLUME_FLOW_RATE,
    "native_unit_of_measurement": UnitOfVolumeFlowRate.LITERS_PER_MINUTE,
    # Without this, US-customary installs would show gal/min.
    "suggested_unit_of_measurement": UnitOfVolumeFlowRate.LITERS_PER_MINUTE,
    "suggested_display_precision": 0,
}


@dataclass(frozen=True, kw_only=True)
class PeakFlowSensorDescription(SensorEntityDescription):
    value: Callable[[PeakFlowCoordinator], Any]


@dataclass(frozen=True, kw_only=True)
class PersonSensorDescription(SensorEntityDescription):
    value: Callable[[Person], Any]


SENSORS: tuple[PeakFlowSensorDescription, ...] = (
    PeakFlowSensorDescription(
        key="pef",
        state_class=SensorStateClass.MEASUREMENT,
        value=lambda c: c.data.latest.pef if c.data.latest else None,
        **_PEF,
    ),
    PeakFlowSensorDescription(
        key="fev1",
        native_unit_of_measurement=UnitOfVolume.LITERS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value=lambda c: c.data.latest.fev1 if c.data.latest else None,
    ),
    PeakFlowSensorDescription(
        key="last_reading",
        device_class=SensorDeviceClass.TIMESTAMP,
        value=lambda c: c.data.latest.when if c.data.latest and c.data.latest.time_known else None,
    ),
    PeakFlowSensorDescription(
        key="personal_best",
        value=lambda c: c.data.personal_best,
        **_PEF,
    ),
    PeakFlowSensorDescription(
        key="pef_percent",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value=lambda c: c.percent_of_reference,
    ),
    PeakFlowSensorDescription(
        key="zone",
        device_class=SensorDeviceClass.ENUM,
        options=ZONES,
        value=lambda c: c.zone,
    ),
    PeakFlowSensorDescription(
        key="unsynced_readings",
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda c: c.data.unsynced,
    ),
    PeakFlowSensorDescription(
        key="last_sync",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda c: c.data.last_sync,
    ),
)

PERSON_SENSORS: tuple[PersonSensorDescription, ...] = (
    PersonSensorDescription(
        key="pef",
        state_class=SensorStateClass.MEASUREMENT,
        value=lambda p: p.stats.latest.pef if p.stats.latest else None,
        **_PEF,
    ),
    PersonSensorDescription(
        key="fev1",
        native_unit_of_measurement=UnitOfVolume.LITERS,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
        value=lambda p: p.stats.latest.fev1 if p.stats.latest else None,
    ),
    PersonSensorDescription(
        key="last_reading",
        device_class=SensorDeviceClass.TIMESTAMP,
        value=lambda p: p.stats.latest.when if p.stats.latest else None,
    ),
    PersonSensorDescription(
        key="personal_best",
        value=lambda p: p.stats.personal_best,
        **_PEF,
    ),
    PersonSensorDescription(
        key="pef_percent",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value=lambda p: p.percent_of_reference,
    ),
    PersonSensorDescription(
        key="zone",
        device_class=SensorDeviceClass.ENUM,
        options=ZONES,
        value=lambda p: p.zone,
    ),
    PersonSensorDescription(
        key="readings",
        entity_category=EntityCategory.DIAGNOSTIC,
        state_class=SensorStateClass.MEASUREMENT,
        value=lambda p: p.stats.count,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PeakFlowConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    if entry.data.get(CONF_KIND) == KIND_PERSON:
        async_add_entities(PersonSensor(entry.runtime_data, d) for d in PERSON_SENSORS)
    else:
        async_add_entities(
            (LastSyncSensor if d.key == "last_sync" else PeakFlowSensor)(entry.runtime_data, d) for d in SENSORS
        )


class PeakFlowSensor(PeakFlowEntity, SensorEntity):
    entity_description: PeakFlowSensorDescription

    def __init__(self, coordinator: PeakFlowCoordinator, description: PeakFlowSensorDescription) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Zone and % follow the owner's settings, which change outside this meter.
        self.async_on_remove(self.coordinator.hub.async_listen(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        # Readings stay valid while the meter is switched off.
        return True

    @property
    def native_value(self) -> Any:
        return self.entity_description.value(self.coordinator)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        c = self.coordinator
        key = self.entity_description.key
        latest = c.data.latest
        if key == "pef" and latest:
            return {"person": c.hub.name_of(latest.person)}
        if key == "pef_percent" and latest:
            reference, origin = c.reference_for_row(latest)
            return {"reference_pef": reference, "reference": origin}
        if key == "last_reading" and latest:
            return {
                "meter_time_known": latest.measured_at is not None,
                "received_at": latest.received_at,
                "reading_id": latest.received_at,
            }
        return None


class LastSyncSensor(PeakFlowSensor, RestoreSensor):
    """Keeps the last sync time over a restart (the readings file does not hold it)."""

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if self.coordinator.data.last_sync is None:
            last = await self.async_get_last_sensor_data()
            # A sync may have finished while the saved value was being fetched.
            if last and isinstance(last.native_value, datetime) and self.coordinator.data.last_sync is None:
                self.coordinator.data.last_sync = last.native_value


class PersonSensor(SensorEntity):
    entity_description: PersonSensorDescription
    _unrecorded_attributes = frozenset({"recent", "per_meter"})  # kept with the readings anyway
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, person: Person, description: PersonSensorDescription) -> None:
        self.person = person
        self.entity_description = description
        self._attr_translation_key = description.key
        self._attr_unique_id = f"{person.entry_id}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"person_{person.entry_id}")},
            name=person.name,
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(self.person.hub.async_listen(self.async_write_ha_state))

    @property
    def native_value(self) -> Any:
        return self.entity_description.value(self.person)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        p = self.person
        key = self.entity_description.key
        if key == "pef_percent":
            return {
                "reference_pef": p.reference_pef,
                "reference": "expected" if p.expected_pef else "personal_best",
            }
        if key == "last_reading" and p.stats.latest:
            return {"received_at": p.stats.latest.received_at}
        if key == "personal_best":
            return {"per_meter": p.best_per_meter}
        if key == "readings":
            return {"recent": p.recent_readings}
        return None
