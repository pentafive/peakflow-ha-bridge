"""Peak Flow Meter: Bluetooth peak-flow meters in Home Assistant, with a profile per person."""

from __future__ import annotations

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, CONF_DEVICE_ID, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_KIND,
    CONF_MODEL,
    CONF_PERSON,
    DOMAIN,
    KIND_PERSON,
    OPTION_UNASSIGNED,
    PERSON_NONE,
    SERVICE_ASSIGN_READING,
    STORAGE_VERSION,
    storage_key,
)
from .coordinator import PeakFlowCoordinator
from .hub import Person, get_hub

METER_PLATFORMS = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.SELECT, Platform.SENSOR]
PERSON_PLATFORMS = [Platform.SENSOR]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

# A meter entry's runtime data is its coordinator; a person entry's is the Person.
type PeakFlowConfigEntry = ConfigEntry[PeakFlowCoordinator | Person]

ATTR_READING_ID = "reading_id"
ASSIGN_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_PERSON, default=""): cv.string,
        vol.Optional(CONF_DEVICE_ID): cv.string,
        vol.Optional(ATTR_READING_ID): cv.string,
    }
)


def _is_person(entry: ConfigEntry) -> bool:
    return entry.data.get(CONF_KIND) == KIND_PERSON


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async def assign_reading(call: ServiceCall) -> None:
        """Give a reading (the newest by default) to a person, or to nobody."""
        hub = get_hub(hass)
        wanted = call.data[CONF_PERSON].strip()
        if wanted.casefold() in ("", OPTION_UNASSIGNED, PERSON_NONE):
            person_id = None
        else:
            person = hub.person(wanted) or hub.person_by_name(wanted)
            if person is None:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="unknown_person", translation_placeholders={"name": wanted}
                )
            person_id = person.entry_id
        reading_id = call.data.get(ATTR_READING_ID)

        meters = list(hub.meters.values())
        if device_id := call.data.get(CONF_DEVICE_ID):
            device = dr.async_get(hass).async_get(device_id)
            meters = [c for c in meters if device and (DOMAIN, c.address) in device.identifiers]
            if not meters:
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_a_meter")
        candidates = [(c, c.find_reading(reading_id)) for c in meters]
        candidates = [(c, r) for c, r in candidates if r is not None]
        if not candidates:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="reading_not_found")
        # Without a device, the newest reading on any meter.
        coordinator, row = max(candidates, key=lambda cr: cr[1].when)
        await coordinator.async_assign(person_id, row.received_at)

    hass.services.async_register(DOMAIN, SERVICE_ASSIGN_READING, assign_reading, schema=ASSIGN_SCHEMA)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: PeakFlowConfigEntry) -> bool:
    hub = get_hub(hass)
    await hub.async_prepare()  # everyone's figures need every meter's readings
    if _is_person(entry):
        person = Person(hub, entry)
        entry.runtime_data = person
        hub.add_person(person)
        entry.async_on_unload(lambda: hub.remove_person(entry.entry_id))
        await hass.config_entries.async_forward_entry_setups(entry, PERSON_PLATFORMS)
        entry.async_on_unload(entry.add_update_listener(_async_person_updated))
        return True

    coordinator = PeakFlowCoordinator(hass, entry, entry.data[CONF_ADDRESS], entry.data.get(CONF_MODEL))
    await coordinator.async_load()  # stored readings first, so entities start with them
    entry.runtime_data = coordinator
    hub.add_meter(entry.entry_id, coordinator)
    entry.async_on_unload(lambda: hub.remove_meter(entry.entry_id))
    await hass.config_entries.async_forward_entry_setups(entry, METER_PLATFORMS)
    await coordinator.async_start()
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: PeakFlowConfigEntry) -> bool:
    if _is_person(entry):
        return await hass.config_entries.async_unload_platforms(entry, PERSON_PLATFORMS)
    await entry.runtime_data.async_stop()
    return await hass.config_entries.async_unload_platforms(entry, METER_PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: PeakFlowConfigEntry) -> None:
    if not _is_person(entry):
        # Delete the stored readings when the meter is removed.
        await Store(hass, STORAGE_VERSION, storage_key(entry.data[CONF_ADDRESS])).async_remove()
        get_hub(hass).forget_meter(entry.entry_id)
        return
    # A removed person's readings stay with their meters, unassigned; no meter keeps
    # sending new readings to someone who no longer exists.
    hub = get_hub(hass)
    for coordinator in list(hub.meters.values()):
        coordinator.forget_person(entry.entry_id)
        await coordinator.async_reassign(entry.entry_id, None)
    for other in hass.config_entries.async_entries(DOMAIN):
        if not _is_person(other) and other.options.get(CONF_PERSON) == entry.entry_id:
            hass.config_entries.async_update_entry(
                other, options={**other.options, CONF_PERSON: PERSON_NONE}
            )


async def _async_options_updated(hass: HomeAssistant, entry: PeakFlowConfigEntry) -> None:
    # Zones are computed on the fly; the personal best depends on the period option.
    entry.runtime_data.refresh_from_options()


async def _async_person_updated(hass: HomeAssistant, entry: PeakFlowConfigEntry) -> None:
    # Name, reference or zone thresholds changed: everything showing them redraws.
    get_hub(hass).async_changed()
