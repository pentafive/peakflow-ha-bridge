"""A stored reading, and loading a meter's readings from disk."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import STORAGE_VERSION, storage_key

_LOGGER = logging.getLogger(__name__)

EPOCH = datetime(1970, 1, 1, tzinfo=dt_util.UTC)
OLDEST = datetime.min.replace(tzinfo=dt_util.UTC)


@dataclass
class StoredReading:
    """One blow as kept on disk. Times are UTC ISO strings."""

    received_at: str  # when Home Assistant got it; unique on its meter, so it names the reading
    pef: int
    fev1: float
    source: str  # "live", "sync" or "history"
    measured_at: str | None = None  # the meter's time if trusted
    # The meter's own identity for this record (Sonmol: its six clock bytes as hex), kept
    # even when it is not a valid or plausible date.
    meter_raw: str | None = None
    paired: bool = False  # a live result matched with the meter's stored copy
    person: str | None = None  # entry id of the person this reading belongs to
    chosen: bool = False  # somebody chose the owner, rather than it being worked out
    extra: dict[str, float] | None = None  # other values the meter reported

    @property
    def key(self) -> tuple[str | None, int, int]:
        return (self.meter_raw, *self.values)

    @property
    def values(self) -> tuple[int, int]:
        return (self.pef, round(self.fev1 * 1000))

    @property
    def has_meter_record(self) -> bool:
        """True if this row stands for a record the meter holds (so it can be matched by key)."""
        return self.source != "live" or self.paired

    @property
    def measured(self) -> datetime | None:
        return dt_util.parse_datetime(self.measured_at) if self.measured_at else None

    @property
    def received(self) -> datetime:
        return dt_util.parse_datetime(self.received_at) or EPOCH

    @property
    def time_known(self) -> bool:
        return self.measured_at is not None or self.source == "live"

    @property
    def when(self) -> datetime:
        """Best known time of the blow, for ordering and picking the latest.

        The meter's time if trusted. A live result without one was received seconds after
        the meter showed it, so receipt time stands in. A downloaded record with no trusted
        time could be from any date, so it sorts as oldest.
        """
        if self.measured:
            return self.measured
        if self.source == "live":
            return self.received
        return OLDEST


@dataclass
class Pick:
    """Someone picked under "Next reading is for". Blows taken from `since` to `until` are
    theirs, also when Home Assistant only gets them later."""

    person: str
    since: datetime
    until: datetime

    def as_dict(self) -> dict[str, str]:
        return {"person": self.person, "since": self.since.isoformat(), "until": self.until.isoformat()}


@dataclass
class MeterFile:
    """What is kept on disk for one meter."""

    readings: list[StoredReading] = field(default_factory=list)
    picks: list[Pick] = field(default_factory=list)


def unique_receipt(received: datetime, taken: set[str]) -> str:
    """`received` as text, moved on by microseconds if another reading already has it."""
    while (text := received.isoformat()) in taken:
        received += timedelta(microseconds=1)
    return text


async def async_load_file(hass: HomeAssistant, address: str) -> MeterFile:
    stored = await Store[dict[str, Any]](hass, STORAGE_VERSION, storage_key(address)).async_load() or {}
    names = {f.name for f in fields(StoredReading)}
    out = MeterFile()
    taken: set[str] = set()
    for row in stored.get("readings", []):
        try:
            values = {k: v for k, v in row.items() if k in names}
            values.setdefault("received_at", values.get("measured_at") or EPOCH.isoformat())
            reading = StoredReading(**values)
            if reading.received_at in taken:
                reading.received_at = unique_receipt(reading.received, taken)
            taken.add(reading.received_at)
            out.readings.append(reading)
        except (TypeError, ValueError, AttributeError):
            _LOGGER.warning("%s: skipping unreadable stored reading %s", address, row)
    for pick in stored.get("picks", []):
        try:
            since, until = (datetime.fromisoformat(pick[k]) for k in ("since", "until"))
            out.picks.append(Pick(pick["person"], since, until))
        except (TypeError, ValueError, KeyError):
            _LOGGER.warning("%s: skipping unreadable pick %s", address, pick)
    return out
