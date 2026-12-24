"""Selectors on a meter for tying a reading to a person.

"Last reading belongs to" moves the newest reading to someone (or nobody) after the blow.
"Next reading is for" picks someone before the blow; it lasts ten minutes.
They appear once at least one person is set up.
"""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import slugify

from . import PeakFlowConfigEntry
from .const import DOMAIN, OPTION_AUTOMATIC, OPTION_UNASSIGNED
from .coordinator import PeakFlowCoordinator
from .entity import PeakFlowEntity

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: PeakFlowConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    hub = coordinator.hub
    added = False

    @callback
    def add_once_there_are_people() -> None:
        nonlocal added
        if added or not hub.persons:
            return
        added = True
        async_add_entities(
            [ReadingPersonSelect(coordinator, "reading_person"), NextPersonSelect(coordinator, "next_person")]
        )

    entry.async_on_unload(hub.async_listen(add_once_there_are_people))
    add_once_there_are_people()


class _PersonSelect(PeakFlowEntity, SelectEntity):
    _nobody: str

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # People are added, renamed and removed outside this meter.
        self.async_on_remove(self.coordinator.hub.async_listen(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        return True

    @property
    def options(self) -> list[str]:
        return [self._nobody, *self.coordinator.hub.names()]

    def _person_id(self, option: str) -> str | None:
        if option == self._nobody:
            return None
        person = self.coordinator.hub.person_by_name(option)
        if person is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="unknown_person", translation_placeholders={"name": option}
            )
        return person.entry_id


class ReadingPersonSelect(_PersonSelect):
    _nobody = OPTION_UNASSIGNED

    @property
    def current_option(self) -> str | None:
        c = self.coordinator
        if c.data.latest is None:
            return None
        return c.hub.name_of(c.data.latest.person) or self._nobody

    async def async_select_option(self, option: str) -> None:
        if self.coordinator.data.latest is None:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="no_reading_yet")
        await self.coordinator.async_assign(self._person_id(option))


class NextPersonSelect(_PersonSelect):
    _nobody = OPTION_AUTOMATIC

    def __init__(self, coordinator: PeakFlowCoordinator, key: str) -> None:
        super().__init__(coordinator, key)
        # Keep "(10 min)" in the name out of the entity id.
        self.entity_id = f"select.{slugify(coordinator.entry.title)}_next_reading_is_for"

    @property
    def current_option(self) -> str | None:
        c = self.coordinator
        return c.hub.name_of(c.next_person) or self._nobody

    async def async_select_option(self, option: str) -> None:
        self.coordinator.set_next_person(self._person_id(option))
