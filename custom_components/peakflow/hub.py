"""People, and the one place that knows every loaded meter.

A reading stays stored with the meter it came from and carries the entry id of the person
it belongs to. A person's sensors are worked out from their readings across all meters,
also those that are disabled or not loaded yet: with only part of the readings the personal
best would be too low, and a bad reading would look good.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.const import CONF_ADDRESS
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util

from . import zones
from .const import (
    CONF_EXPECTED_PEF,
    CONF_GREEN_PCT,
    CONF_KIND,
    CONF_PB_DAYS,
    CONF_YELLOW_PCT,
    DEFAULT_EXPECTED_PEF,
    DEFAULT_GREEN_PCT,
    DEFAULT_PB_DAYS,
    DEFAULT_YELLOW_PCT,
    DOMAIN,
    KIND_PERSON,
)
from .readings import StoredReading, async_load_file

if TYPE_CHECKING:
    from .coordinator import PeakFlowCoordinator

_LOGGER = logging.getLogger(__name__)

# A person's best on one meter counts for that meter once there are enough readings on it
# (zones.MIN_READINGS_FOR_BEST), spread over at least this long. Until then the best over all
# meters is used: a few readings from one bad week would otherwise become the standard.
OWN_BEST_SPREAD = timedelta(days=14)
RECENT_READINGS = 20


@dataclass
class PersonStats:
    latest: StoredReading | None = None
    latest_meter: str | None = None  # entry id of the meter it was taken on
    personal_best: int | None = None  # over all meters
    pool: int = 0  # readings the personal best is taken from
    best_by_meter: dict[str, int] = field(default_factory=dict)
    own_best: dict[str, int] = field(default_factory=dict)  # those with enough readings to go by
    count: int = 0
    recent: list[tuple[str, StoredReading]] = field(default_factory=list)  # newest first


def _enough_to_go_by(readings: list[StoredReading]) -> bool:
    times = [r.when for r in readings if r.time_known]
    return len(times) >= zones.MIN_READINGS_FOR_BEST and max(times) - min(times) >= OWN_BEST_SPREAD


class Person:
    """One person's settings and the figures derived from their readings."""

    def __init__(self, hub: PeakFlowHub, entry: Any) -> None:
        self.hub = hub
        self.entry = entry
        self._stats: PersonStats | None = None
        self._generation = -1

    @property
    def entry_id(self) -> str:
        return self.entry.entry_id

    @property
    def name(self) -> str:
        return self.entry.title

    def _opt(self, key: str, default: Any) -> Any:
        return self.entry.options.get(key, default)

    @property
    def expected_pef(self) -> int:
        return int(self._opt(CONF_EXPECTED_PEF, DEFAULT_EXPECTED_PEF))

    @property
    def stats(self) -> PersonStats:
        if self._stats is None or self._generation != self.hub.generation:
            rows = self.hub.readings_for(self.entry_id)
            dated = sorted((x for x in rows if x[1].time_known), key=lambda x: x[1].when, reverse=True)
            days = int(self._opt(CONF_PB_DAYS, DEFAULT_PB_DAYS))
            since = dt_util.utcnow() - timedelta(days=days)
            pool: dict[str, list[StoredReading]] = {}
            for meter, r in rows:
                if not days or (r.time_known and r.when >= since):
                    pool.setdefault(meter, []).append(r)
            best = {m: max(r.pef for r in v) for m, v in pool.items()}
            self._stats = PersonStats(
                latest=dated[0][1] if dated else None,
                latest_meter=dated[0][0] if dated else None,
                personal_best=max(best.values(), default=None),
                pool=sum(len(v) for v in pool.values()),
                best_by_meter=best,
                own_best={m: best[m] for m, v in pool.items() if _enough_to_go_by(v)},
                count=len(rows),
                recent=dated[:RECENT_READINGS],
            )
            self._generation = self.hub.generation
        return self._stats

    def reference_on(self, meter: str | None) -> int | None:
        """What a reading on this meter is judged against: the expected PEF if set, otherwise
        the personal best on that meter, because meters differ from one another. None while
        there are too few readings to say."""
        if self.expected_pef:
            return self.expected_pef
        if not self.hub.complete or self.stats.pool < zones.MIN_READINGS_FOR_BEST:
            return None
        return self.stats.own_best.get(meter or "") or self.stats.personal_best

    @property
    def reference_pef(self) -> int | None:
        """The reference for the latest reading."""
        return self.reference_on(self.stats.latest_meter)

    def percent_for(self, pef: int, meter: str | None) -> int | None:
        return zones.percent(pef, self.reference_on(meter))

    def zone_for(self, pef: int, meter: str | None) -> str | None:
        return zones.zone(
            self.percent_for(pef, meter),
            int(self._opt(CONF_GREEN_PCT, DEFAULT_GREEN_PCT)),
            int(self._opt(CONF_YELLOW_PCT, DEFAULT_YELLOW_PCT)),
        )

    @property
    def percent_of_reference(self) -> int | None:
        latest = self.stats.latest
        return self.percent_for(latest.pef, self.stats.latest_meter) if latest else None

    @property
    def zone(self) -> str | None:
        latest = self.stats.latest
        return self.zone_for(latest.pef, self.stats.latest_meter) if latest else None

    @property
    def best_per_meter(self) -> list[dict[str, Any]]:
        """The best on each meter. `in_use`: readings on that meter are judged against it."""
        # A list, because two meters can have the same name.
        return [
            {"meter": self.hub.meter_name(m), "personal_best": b, "in_use": m in self.stats.own_best}
            for m, b in self.stats.best_by_meter.items()
        ]

    @property
    def recent_readings(self) -> list[dict[str, Any]]:
        """The latest readings with the time each was taken. A reading without a usable time
        is counted, but not listed."""
        out = []
        for meter, r in self.stats.recent:
            out.append(
                {
                    "time": r.when.isoformat(),
                    "pef": r.pef,
                    "fev1": r.fev1,
                    "percent": self.percent_for(r.pef, meter),
                    "zone": self.zone_for(r.pef, meter),
                    "meter": self.hub.meter_name(meter),
                    "reading_id": r.received_at,
                }
            )
        return out


class PeakFlowHub:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.meters: dict[str, PeakFlowCoordinator] = {}
        self.persons: dict[str, Person] = {}
        self._away: dict[str, list[StoredReading]] = {}  # readings of meters that are not loaded
        self._others: dict[str, Person] = {}  # people whose entry is not loaded
        self._unreadable: set[str] = set()  # meters whose stored readings could not be read
        # Readings a meter sent that are not on disk yet, by meter: they outlive a reload.
        self.unsaved: dict[str, list] = {}
        self._load_lock = asyncio.Lock()
        self.generation = 0  # bumped whenever readings, ownership or settings change
        self._listeners: list[Callable[[], None]] = []

    # ------------------------------------------------------------ registry
    async def async_prepare(self) -> None:
        """Read the stored readings of every meter that is set up, loaded or not. Awaited
        before any entity is created."""
        async with self._load_lock:
            for entry in self.hass.config_entries.async_entries(DOMAIN):
                known = entry.entry_id in self.meters or entry.entry_id in self._away
                if known or entry.data.get(CONF_KIND) == KIND_PERSON:
                    continue
                try:
                    file = await async_load_file(self.hass, entry.data[CONF_ADDRESS])
                except Exception:
                    # The meter's own setup reports it; other meters and people carry on.
                    _LOGGER.exception("%s: could not read the stored readings", entry.title)
                    self._unreadable.add(entry.entry_id)
                    continue
                self._unreadable.discard(entry.entry_id)
                if entry.entry_id not in self.meters:
                    self._away[entry.entry_id] = file.readings
            self.invalidate()

    @property
    def complete(self) -> bool:
        """False while some meter's readings are missing: a best could be higher than it looks."""
        return not self._unreadable

    def person(self, person_id: str | None) -> Person | None:
        """The person with this entry id, also while their entry is disabled or not loaded."""
        if not person_id:
            return None
        if person := self.persons.get(person_id):
            return person
        entry = self.hass.config_entries.async_get_entry(person_id)
        if entry is None or entry.data.get(CONF_KIND) != KIND_PERSON:
            self._others.pop(person_id, None)
            return None
        other = self._others.get(person_id)
        if other is None or other.entry is not entry:
            other = self._others[person_id] = Person(self, entry)
        return other

    def person_by_name(self, name: str) -> Person | None:
        wanted = name.strip().casefold()
        for p in self.persons.values():
            if p.name.casefold() == wanted:
                return p
        return None

    def names(self) -> list[str]:
        return sorted((p.name for p in self.persons.values()), key=str.casefold)

    def name_of(self, person_id: str | None) -> str | None:
        p = self.person(person_id)
        return p.name if p else None

    @callback
    def add_meter(self, entry_id: str, coordinator: PeakFlowCoordinator) -> None:
        self.meters[entry_id] = coordinator
        self._unreadable.discard(entry_id)
        self._away.pop(entry_id, None)
        self.async_changed()

    @callback
    def remove_meter(self, entry_id: str) -> None:
        """The meter's entry was unloaded; its readings still count."""
        if (coordinator := self.meters.pop(entry_id, None)) is not None:
            self._away[entry_id] = coordinator.data.readings
            self.async_changed()

    @callback
    def forget_meter(self, entry_id: str) -> None:
        """The meter was removed, and its readings with it."""
        self._away.pop(entry_id, None)
        self._unreadable.discard(entry_id)
        self.unsaved.pop(entry_id, None)
        self.async_changed()

    @callback
    def add_person(self, person: Person) -> None:
        self.persons[person.entry_id] = person
        self.async_changed()

    @callback
    def remove_person(self, entry_id: str) -> None:
        if self.persons.pop(entry_id, None) is not None:
            self.async_changed()

    # ------------------------------------------------------------ readings
    def readings_for(self, person_id: str) -> list[tuple[str, StoredReading]]:
        """A person's readings, each with the entry id of the meter it was taken on."""
        by_meter = {**self._away, **{m: c.data.readings for m, c in self.meters.items()}}
        return [(m, r) for m, readings in by_meter.items() for r in readings if r.person == person_id]

    def meter_name(self, entry_id: str) -> str:
        """The meter's name as its owner sees it."""
        devices = dr.async_entries_for_config_entry(dr.async_get(self.hass), entry_id)
        if name := next((d.name_by_user for d in devices if d.name_by_user), None):
            return name
        entry = self.hass.config_entries.async_get_entry(entry_id)
        return entry.title if entry else ""

    # ----------------------------------------------------------- listeners
    @callback
    def async_listen(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        self._listeners.append(listener)

        @callback
        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    def invalidate(self) -> None:
        """Readings changed: figures derived from them must be worked out again."""
        self.generation += 1

    @callback
    def async_changed(self) -> None:
        """Something changed that people's entities or the meters' selectors show."""
        self.invalidate()
        for listener in list(self._listeners):
            listener()


def get_hub(hass: HomeAssistant) -> PeakFlowHub:
    hub = hass.data.get(DOMAIN)
    if hub is None:
        hub = hass.data[DOMAIN] = PeakFlowHub(hass)
    return hub
