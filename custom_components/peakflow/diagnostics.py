"""Diagnostics download: settings, state and the last frames exchanged with the meter."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from . import PeakFlowConfigEntry
from .const import CONF_KIND, KIND_PERSON

# The meter's own name for a reading, which on the SpiroLink includes the meter's id.
TO_REDACT = {"meter_raw"}


def _frames(frames: list[tuple[str, str, str]], secrets: set[bytes]) -> list[dict[str, str]]:
    """The frames as hex, with the meter's id blanked out, also where it is cut in two."""
    out = [{"t": t, "dir": d, "hex": h.split()} for t, d, h in frames]
    for direction in {f["dir"] for f in out}:
        cells = [(f["hex"], i) for f in out if f["dir"] == direction for i in range(len(f["hex"]))]
        data = bytes(int(row[i], 16) for row, i in cells)
        for secret in secrets:
            at = data.find(secret)
            while at >= 0:
                for row, i in cells[at : at + len(secret)]:
                    row[i] = "**"
                at = data.find(secret, at + 1)
    return [{**f, "hex": " ".join(f["hex"])} for f in out]


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: PeakFlowConfigEntry
) -> dict[str, Any]:
    if entry.data.get(CONF_KIND) == KIND_PERSON:
        p = entry.runtime_data
        stats = p.stats
        return {
            "kind": "person",
            "options": dict(entry.options),
            "readings": stats.count,
            "latest": async_redact_data(asdict(stats.latest), TO_REDACT) if stats.latest else None,
            "personal_best": stats.personal_best,
            "personal_best_by_meter": stats.best_by_meter,
            "own_best_in_use": stats.own_best,
            "reference_pef": p.reference_pef,
        }
    c = entry.runtime_data
    info = c.driver.info
    return {
        "kind": "meter",
        "model": info.key,
        "verified_on_a_real_meter": info.verified,
        "options": dict(entry.options),
        "mode": "mark synced" if c.mark_synced else "read-only",
        "stay_connected": c.stay_connected,
        "connected": c.data.connected,
        "in_range": c.data.in_range,
        "unsynced": c.data.unsynced,
        "last_sync": c.data.last_sync.isoformat() if c.data.last_sync else None,
        "stored_readings": len(c.data.readings),
        "readings_by_person": dict(Counter(r.person or "unassigned" for r in c.data.readings)),
        "latest": async_redact_data(asdict(c.data.latest), TO_REDACT) if c.data.latest else None,
        "personal_best": c.data.personal_best,
        "frames": _frames(list(c.frames), c.driver.secrets()),
    }
