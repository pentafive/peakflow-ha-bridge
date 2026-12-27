"""What every meter driver shares.

The coordinator owns the Bluetooth connection, the stored readings and the entities. A
driver owns one meter family's conversation: the handshake, how readings are fetched or
received, and how they are acknowledged. The coordinator is the driver's `link`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..coordinator import PeakFlowCoordinator


@dataclass(frozen=True)
class ModelInfo:
    key: str  # stored in the config entry
    manufacturer: str
    model: str
    title: str  # default name of a newly added meter
    service_uuid: str
    notify_uuid: str
    write_uuid: str
    verified: bool  # tested against a real meter
    # True if readings only arrive while connected, as they are taken. Home Assistant then
    # stays connected until the meter is switched off.
    live_only: bool = False
    # True if unrelated devices can look the same over Bluetooth.
    has_lookalikes: bool = False
    # Seconds to leave the meter alone after it appears, for one that can't take a connection during a blow.
    settle_seconds: float = 0.0


@dataclass(frozen=True)
class MeterReading:
    """One blow as a driver hands it to the coordinator."""

    pef: int  # L/min
    fev1: float  # litres
    measured_at: datetime | None = None  # the meter's own time (aware), if it gave one
    # The meter's identity for a record it stores (kept even when it is not a valid date),
    # so the same record is never saved twice. None for a result with no stored identity.
    ident: str | None = None
    extra: dict[str, float] | None = None  # other values the meter reported (FVC, ...)


class MeterDriver:
    """Base class. `on_notify` and `on_disconnect` run on the event loop and must not block."""

    info: ModelInfo

    def __init__(self, link: PeakFlowCoordinator) -> None:
        self.link = link
        self.heard = False  # the meter has sent something meaningful on this connection

    def on_notify(self, raw: bytes, received: datetime) -> bool:
        """Handle one notification. True if it was a valid frame (counts as activity)."""
        raise NotImplementedError

    def secrets(self) -> set[bytes]:
        """What to blank out of the frames in a diagnostics download, like the meter's id."""
        return set()

    def on_disconnect(self) -> None:
        """The link dropped: fail anything waiting for a reply."""

    async def handshake(self) -> None:
        """Run once after connecting, before the first sync."""

    async def sync(self) -> bool | None:
        """Fetch what the meter holds. Called with the coordinator's sync lock held.
        True: all of it. False: not all, try again. None: this meter has nothing to fetch."""
