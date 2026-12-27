"""Constants for the Peak Flow Meter integration."""

from __future__ import annotations

DOMAIN = "peakflow"

# Config entry data. One integration holds two kinds of entry: a meter, or a person
# whose readings are tracked. Entries created before kinds existed are meters.
CONF_KIND = "kind"
KIND_METER = "meter"
KIND_PERSON = "person"
CONF_MODEL = "model"  # which meter family (see meters/); missing = the first one supported

# Meter options
CONF_EXPECTED_PEF = "expected_pef"  # 0 = not set: zones use the personal best
CONF_SEND_EXPECTED = "send_expected_to_meter"
CONF_SET_CLOCK = "set_clock"
CONF_GREEN_PCT = "green_percent"
CONF_YELLOW_PCT = "yellow_percent"
CONF_PB_DAYS = "personal_best_days"  # 0 = all time
CONF_MARK_SYNCED = "mark_synced"  # acknowledge records on the meter (the phone app then won't get them)
CONF_STAY_CONNECTED = "stay_connected"  # hold the link for live results (blocks the phone app)
CONF_PERSON = "person"  # whose readings this meter takes: a person's entry id, or PERSON_NONE
CONF_ASSIGN_EXISTING = "assign_existing"  # form-only: also give that person the unassigned readings
PERSON_NONE = "none"  # readings arrive unassigned
# Person options: CONF_EXPECTED_PEF, CONF_GREEN_PCT, CONF_YELLOW_PCT and CONF_PB_DAYS, as above.
CONF_NAME = "name"

DEFAULT_EXPECTED_PEF = 0
DEFAULT_SEND_EXPECTED = False
DEFAULT_SET_CLOCK = True
DEFAULT_GREEN_PCT = 80  # standard asthma action-plan bands
DEFAULT_YELLOW_PCT = 50
DEFAULT_PB_DAYS = 365
# On by default: Home Assistant is meant to replace the phone app, so it takes each reading
# off the meter (or acknowledges it) once it is safely stored.
DEFAULT_MARK_SYNCED = True
DEFAULT_STAY_CONNECTED = False

ZONE_GREEN = "green"
ZONE_YELLOW = "yellow"
ZONE_RED = "red"
ZONES = [ZONE_GREEN, ZONE_YELLOW, ZONE_RED]

EVENT_READING = f"{DOMAIN}_reading"
EVENT_ASSIGNED = f"{DOMAIN}_reading_assigned"
SERVICE_ASSIGN_READING = "assign_reading"

# Select options that are not a person
OPTION_UNASSIGNED = "unassigned"
OPTION_AUTOMATIC = "automatic"
RESERVED_NAMES = frozenset({OPTION_UNASSIGNED, OPTION_AUTOMATIC, PERSON_NONE})

# "Next reading is for": how long a pick lasts, and how much earlier than the pick a blow's
# own time may be and still count (clock differences between the meter and Home Assistant).
NEXT_PERSON_SECONDS = 600.0
NEXT_PERSON_SLACK = 5.0
PICKS_KEPT = 50  # earlier picks, for readings that arrive late

# Timing
COMMAND_TIMEOUT = 3.0  # s to wait for the meter's reply to one command
COMMAND_RETRIES = 1
CONNECT_BACKOFF = 10.0  # s to wait after a failed connection attempt; doubles per failure
RETRY_BACKOFF = 30.0  # s to wait before reconnecting after a failed session; doubles per failure
MAX_RETRY_BACKOFF = 300.0
# One attempt at a time (20 s): two blows taken on a real meter while an attempt was hanging
# were never seen again, not even in the meter's own queue.
CONNECT_ATTEMPTS = 1
SHORT_SESSION = 15.0  # s: a session the meter ends sooner than this is followed by a pause
METER_DROP_PAUSE = 5.0  # s, doubling each time in a row
WATCHDOG_SECONDS = 30.0  # s between checks that a link held open is still there
LOOKALIKE_SECONDS = 60.0  # s a "SpiroLink" that never sent anything may keep the link
MIN_COMMAND_GAP = 0.15  # s between commands, so we don't rush the meter
MAX_RECORDS_PER_SYNC = 500  # most readings one sync will drain from the queue
RELEASE_HOLDOFF = 1800.0  # s at most HA leaves the meter alone after letting go (safety net)
IDLE_TIMEOUT = 45.0  # s without activity before HA lets go even with "Stay connected" (lets the meter sleep)
# After letting go, the meter pauses advertising for a while (seen 8 s and 29 s) and then
# advertises again while still on. Only a silence this long means it slept or was switched
# off (or the app is using it), so the next advertisement is a fresh start: connect then.
METER_GONE_GAP = 40.0
IN_RANGE_SECONDS = 15.0  # the meter counts as in range this long after its last advertisement

# A live result is paired with the meter's stored copy of the same blow when the values
# match and the meter time is within this window of when HA received the live result.
LIVE_MATCH_WINDOW = 300  # s
# How long before a live result its stored copy can have been taken and fetched. Two blows
# cannot be this close: the meter needs about 13 s for each.
LIVE_COPY_LEAD = 10  # s
# Meter timestamps are only trusted if plausible: not before this year (an unset clock
# reads 2000-01-01) and not more than this far ahead of when HA received them.
MIN_TRUSTED_YEAR = 2020
MAX_CLOCK_AHEAD = 600  # s

STORAGE_VERSION = 1
STORED_READINGS = 5000  # newest readings kept
MAX_UNSAVED = 50  # readings held in memory while the disk refuses them
FRAME_LOG_SIZE = 100  # frames kept for the diagnostics download


def storage_key(address: str) -> str:
    return f"{DOMAIN}.{address.replace(':', '').lower()}"
