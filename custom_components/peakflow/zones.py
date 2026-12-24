"""Zone arithmetic shared by meters and people."""

from __future__ import annotations

from .const import ZONE_GREEN, ZONE_RED, ZONE_YELLOW

# A personal best is only something to judge a reading against once there are this many
# readings behind it: the first blow would otherwise always be 100 %, and green on a bad day.
MIN_READINGS_FOR_BEST = 5


def percent(pef: int, reference: int | None) -> int | None:
    """PEF as a whole percentage of the reference, rounded down: 79.97 % is not yet 80 %,
    and whatever shows this number agrees with the zone."""
    return pef * 100 // reference if reference else None


def zone(pct: int | None, green_from: int, yellow_from: int) -> str | None:
    if pct is None:
        return None
    if pct >= green_from:
        return ZONE_GREEN
    if pct >= yellow_from:
        return ZONE_YELLOW
    return ZONE_RED
