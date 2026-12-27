"""Connection, storage and ownership of readings for one meter.

Nothing polls. A meter only advertises while switched on; each advertisement any adapter
or proxy hears can start a session: connect, let the meter's driver (see meters/) run its
handshake and fetch what the meter holds, then either let go or stay connected for live
results until the meter has been idle for a while.

What is specific to a meter family lives in its driver. This module owns what is common:
- the connection: growing backoff after failures, letting go so the meter can sleep, and
  leaving it alone until it has been silent long enough to have slept;
- the stored readings: a reading is on disk before a driver may acknowledge or remove it
  on the meter. Every reading has an identity (the meter's own, plus PEF and FEV1), and a
  live result is paired one-to-one with the meter's stored copy of the same blow;
- whose reading it is: each reading carries the entry id of one person, or none. Who was
  picked for the next reading is kept with the time it applied, so a reading that arrives
  late still goes to the person who took it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
import time
from collections import deque
from collections.abc import Coroutine
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

from bleak import BleakClient
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection
from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import STORAGE_DIR
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util
from homeassistant.util.file import write_utf8_file_atomic

from . import zones
from .const import (
    CONF_EXPECTED_PEF,
    CONF_GREEN_PCT,
    CONF_MARK_SYNCED,
    CONF_PB_DAYS,
    CONF_PERSON,
    CONF_STAY_CONNECTED,
    CONF_YELLOW_PCT,
    CONNECT_ATTEMPTS,
    CONNECT_BACKOFF,
    DEFAULT_EXPECTED_PEF,
    DEFAULT_GREEN_PCT,
    DEFAULT_MARK_SYNCED,
    DEFAULT_PB_DAYS,
    DEFAULT_STAY_CONNECTED,
    DEFAULT_YELLOW_PCT,
    DOMAIN,
    EVENT_ASSIGNED,
    EVENT_READING,
    FRAME_LOG_SIZE,
    IDLE_TIMEOUT,
    IN_RANGE_SECONDS,
    LIVE_COPY_LEAD,
    LIVE_MATCH_WINDOW,
    LOOKALIKE_SECONDS,
    MAX_CLOCK_AHEAD,
    MAX_RETRY_BACKOFF,
    MAX_UNSAVED,
    METER_DROP_PAUSE,
    METER_GONE_GAP,
    MIN_TRUSTED_YEAR,
    NEXT_PERSON_SECONDS,
    NEXT_PERSON_SLACK,
    PERSON_NONE,
    PICKS_KEPT,
    RELEASE_HOLDOFF,
    RETRY_BACKOFF,
    SHORT_SESSION,
    STORAGE_VERSION,
    STORED_READINGS,
    WATCHDOG_SECONDS,
    storage_key,
)
from .hub import Person, get_hub
from .meters import PROTOCOL_ERRORS, MeterReading, create_driver
from .readings import EPOCH, Pick, StoredReading, async_load_file, unique_receipt

_LOGGER = logging.getLogger(__name__)

NEW, DUPLICATE, PAIRED = "new", "duplicate", "paired"


class PersistError(Exception):
    """Readings could not be written to disk; nothing may be acknowledged."""


@dataclass
class PeakFlowData:
    """Everything the entities show."""

    readings: list[StoredReading] = field(default_factory=list)
    latest: StoredReading | None = None
    personal_best: int | None = None
    pool: int = 0  # readings the personal best is taken from
    connected: bool = False
    in_range: bool = False
    unsynced: int | None = None
    last_sync: datetime | None = None


class PeakFlowCoordinator(DataUpdateCoordinator[PeakFlowData]):
    """Owns the meter's connection and the stored readings."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, address: str, model: str | None = None) -> None:
        super().__init__(hass, _LOGGER, name=f"{DOMAIN} {address}", config_entry=entry)
        self.address = address
        self.entry = entry
        self.hub = get_hub(hass)
        self.driver = create_driver(model, self)
        self._key = storage_key(address)
        self._cancel_callbacks: list[CALLBACK_TYPE] = []
        self._session: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()
        self._client: BleakClient | None = None
        self._disconnected = asyncio.Event()
        self._sync_lock = asyncio.Lock()
        self._sync_idle = asyncio.Event()  # no sync is running
        self._sync_idle.set()
        self._sync_complete = False  # how the last sync went
        self._resync = False
        self._retrying = False  # this sync only repeats a failed one: not activity
        self._reconnect_after = 0.0
        self._failures = 0  # consecutive failed connections or sessions, for the growing backoff
        self._drops = 0  # consecutive sessions the meter ended soon after connecting
        self._connected_at = EPOCH
        self._last_activity = 0.0  # last command reply or live result, for the idle timeout
        self._released = False  # the current hold-off comes from letting go, not a failure
        self._last_adv = 0.0
        self._settled_at = 0.0  # no connection before this: someone may be blowing (see settle_seconds)
        self._settle_timer: CALLBACK_TYPE | None = None
        self._stopping = False
        self._range_timer: CALLBACK_TYPE | None = None
        self._retry_timer: CALLBACK_TYPE | None = None
        # "Next reading is for": who was picked ahead of a blow, and when that applied
        self._picks: list[Pick] = []  # oldest first
        self._pick: Pick | None = None  # the one running now
        self._next_timer: CALLBACK_TYPE | None = None
        self._write_future: asyncio.Future | None = None
        # transaction state (only ever one, under _sync_lock)
        self._snapshot: list[StoredReading] = []
        self._undo: list[tuple[StoredReading, str, Any]] = []
        self._moved: list[StoredReading] = []  # readings whose owner this corrects
        self._dirty = False
        self._committed = False
        self._picks_dirty = False  # who was picked is not on disk yet
        # Readings the meter sent by itself that are not saved yet; it may not send them again.
        self._unsaved: list[tuple[MeterReading, str, datetime]] = self.hub.unsaved.setdefault(entry.entry_id, [])
        self.frames: deque[tuple[str, str, str]] = deque(maxlen=FRAME_LOG_SIZE)
        self.data = PeakFlowData()

    async def _async_update_data(self) -> PeakFlowData:
        # Nothing to poll; homeassistant.update_entity just redraws current state.
        return self.data

    # ------------------------------------------------------------------ setup
    async def async_load(self) -> None:
        file = await async_load_file(self.hass, self.address)
        self.data = PeakFlowData(readings=file.readings)
        self._picks = file.picks
        self._refresh_derived()

    async def async_start(self) -> None:
        self._cancel_callbacks.append(
            bluetooth.async_register_advertisement_callback(
                self.hass, self._async_on_advertisement, self.address
            )
        )
        if self._picks and self._picks[-1].until > dt_util.utcnow():
            self._pick = self._picks[-1]  # picked just before a restart
            self._arm_pick_timer()
        if self._unsaved:
            self._schedule_retry()  # left over from before a reload
        if bluetooth.async_address_present(self.hass, self.address, connectable=True):
            self._last_adv = time.monotonic()
            self._settle()
            self._mark_in_range()
            self._start_session()

    async def async_stop(self) -> None:
        self._stopping = True
        for cancel in (*self._cancel_callbacks, self._range_timer, self._retry_timer, self._next_timer, self._settle_timer):
            if cancel:
                cancel()
        self._cancel_callbacks.clear()
        tasks = [t for t in (self._session, *self._tasks) if t and not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._write_future is not None and not self._write_future.done():
            await asyncio.wait([self._write_future])  # let an in-flight file write finish
        if self._picks_dirty:
            with contextlib.suppress(PersistError):
                await self._persist()
        await self._disconnect()

    # ------------------------------------------------------------- options
    def option(self, key: str, default: Any) -> Any:
        return self.entry.options.get(key, default)

    _opt = option

    @property
    def mark_synced(self) -> bool:
        return bool(self._opt(CONF_MARK_SYNCED, DEFAULT_MARK_SYNCED))

    @property
    def stay_connected(self) -> bool:
        return self.driver.info.live_only or bool(self._opt(CONF_STAY_CONNECTED, DEFAULT_STAY_CONNECTED))

    @property
    def default_person(self) -> str | None:
        """Entry id of the person every reading on this meter belongs to, if one is set."""
        pid = self._opt(CONF_PERSON, PERSON_NONE)
        return pid if pid and pid != PERSON_NONE else None

    @property
    def expected_pef(self) -> int:
        """The expected PEF a driver may send to the meter: the meter's person's, if it
        has one, otherwise the meter's own setting."""
        person = self.hub.person(self.default_person)
        if person is not None:
            return person.expected_pef
        return int(self._opt(CONF_EXPECTED_PEF, DEFAULT_EXPECTED_PEF))

    # Figures for readings nobody owns use the meter's own settings; an owned reading is
    # judged against its owner's reference and zones.
    @property
    def reference_pef(self) -> int | None:
        """Expected PEF if the user set one, otherwise the personal best once there are
        enough readings behind it."""
        if expected := int(self._opt(CONF_EXPECTED_PEF, DEFAULT_EXPECTED_PEF)):
            return expected
        return self.data.personal_best if self.data.pool >= zones.MIN_READINGS_FOR_BEST else None

    def percent_for(self, pef: int) -> int | None:
        return zones.percent(pef, self.reference_pef)

    def zone_for(self, pef: int) -> str | None:
        return zones.zone(
            self.percent_for(pef),
            int(self._opt(CONF_GREEN_PCT, DEFAULT_GREEN_PCT)),
            int(self._opt(CONF_YELLOW_PCT, DEFAULT_YELLOW_PCT)),
        )

    def owner_of(self, row: StoredReading | None) -> Person | None:
        """The person a reading belongs to, if that person still exists."""
        return self.hub.person(row.person) if row else None

    def reference_for_row(self, row: StoredReading) -> tuple[int | None, str]:
        """The reference PEF a reading is judged against, and where it comes from."""
        owner = self.owner_of(row)
        if owner is not None:
            return owner.reference_on(self.entry.entry_id), "expected" if owner.expected_pef else "personal_best"
        expected = int(self._opt(CONF_EXPECTED_PEF, DEFAULT_EXPECTED_PEF))
        return self.reference_pef, "expected" if expected else "personal_best"

    def percent_for_row(self, row: StoredReading) -> int | None:
        owner = self.owner_of(row)
        return owner.percent_for(row.pef, self.entry.entry_id) if owner else self.percent_for(row.pef)

    def zone_for_row(self, row: StoredReading) -> str | None:
        owner = self.owner_of(row)
        return owner.zone_for(row.pef, self.entry.entry_id) if owner else self.zone_for(row.pef)

    @property
    def percent_of_reference(self) -> int | None:
        return self.percent_for_row(self.data.latest) if self.data.latest else None

    @property
    def zone(self) -> str | None:
        return self.zone_for_row(self.data.latest) if self.data.latest else None

    # ------------------------------------------------------- user actions
    async def async_sync_now(self) -> None:
        """Sync button: sync now if connected, otherwise connect straight away."""
        if self.data.connected:
            self.track(self.run_sync_logged(), "sync")
        else:
            self._reconnect_after = 0.0
            self._released = False
            self._settled_at = 0.0
            self._start_session()

    # --------------------------------------------------------- connection
    @callback
    def _async_on_advertisement(self, service_info: bluetooth.BluetoothServiceInfoBleak) -> None:
        # Fires for every advertisement, even unchanged ones, before the Bluetooth manager
        # records it; start the session on the next loop turn.
        if not service_info.connectable:
            return
        now = time.monotonic()
        if self._released and now - self._last_adv >= METER_GONE_GAP:
            # Silent long enough since HA let go (or since its last advertisement) that it
            # must have slept or been switched off: this is a fresh start.
            self._released = False
            self._reconnect_after = 0.0
        if not self.data.in_range:
            _LOGGER.debug("%s: advertising", self.address)
            # Just switched on, unless this only follows a gap in a weak signal: waiting again after
            # every gap could put the connection off for ever.
            if not self._released and now - min(self._settled_at, self._last_adv) >= METER_GONE_GAP:
                self._settle()
        self._last_adv = now
        self._mark_in_range()
        self.hass.loop.call_soon(self._start_session)

    @callback
    def _settle(self) -> None:
        """Leave the meter alone for a moment, if it can't take a connection during a blow."""
        wait = self.driver.info.settle_seconds
        if not wait:
            return
        self._settled_at = time.monotonic() + wait
        if self._settle_timer:
            self._settle_timer()
        self._settle_timer = async_call_later(self.hass, wait, self._settle_expired)
        _LOGGER.debug("%s: connecting in %.0f s, so a blow can finish first", self.address, wait)

    @callback
    def _settle_expired(self, _now: datetime) -> None:
        self._settle_timer = None
        self._settled_at = min(self._settled_at, time.monotonic())
        if self.data.in_range:  # otherwise the next advertisement connects
            self._start_session()

    @callback
    def _mark_in_range(self) -> None:
        if self._range_timer:
            self._range_timer()
        self._range_timer = async_call_later(self.hass, IN_RANGE_SECONDS, self._range_expired)
        if not self.data.in_range:
            self.data.in_range = True
            self.async_update_listeners()

    @callback
    def _range_expired(self, _now: datetime) -> None:
        self._range_timer = None
        if self.data.in_range:
            self.data.in_range = False
            self.async_update_listeners()

    @callback
    def _start_session(self) -> None:
        if self._stopping:
            return
        if self._session and not self._session.done():
            return
        if time.monotonic() < max(self._reconnect_after, self._settled_at):
            return
        self._session = self.entry.async_create_background_task(
            self.hass, self._async_session(), f"{DOMAIN} session {self.address}"
        )

    def _back_off(self, first: float) -> float:
        """Wait before the next connection, longer after each failure in a row."""
        self._failures += 1
        backoff = min(first * 2 ** (self._failures - 1), MAX_RETRY_BACKOFF)
        self._reconnect_after = time.monotonic() + backoff
        self._released = False
        return backoff

    async def _async_session(self) -> None:
        ble_device = bluetooth.async_ble_device_from_address(self.hass, self.address, connectable=True)
        if ble_device is None:
            return
        _LOGGER.debug("%s: connecting", self.address)
        try:
            client = await establish_connection(
                BleakClientWithServiceCache,
                ble_device,
                self.entry.title,
                disconnected_callback=self._on_disconnected,
                ble_device_callback=lambda: bluetooth.async_ble_device_from_address(
                    self.hass, self.address, connectable=True
                )
                or ble_device,
                max_attempts=CONNECT_ATTEMPTS,
            )
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - any failure backs off
            level = logging.DEBUG if isinstance(err, BleakError | TimeoutError) else logging.WARNING
            backoff = self._back_off(CONNECT_BACKOFF)
            _LOGGER.log(level, "%s: could not connect (retry in %.0f s): %s", self.address, backoff, err)
            return

        # A fresh event: failed attempts inside establish_connection may have set the old one.
        self._disconnected = asyncio.Event()
        self._client = client
        self._connected_at = dt_util.utcnow()
        started = time.monotonic()
        ok = False
        try:
            if not client.is_connected:
                raise BleakError("link dropped right after connecting")
            await client.start_notify(self.driver.info.notify_uuid, self._on_notify)
            self._set_connected(True)
            await self.driver.handshake()
            await self._run_sync()
            # A live result during the handshake may have started a sync already: let it finish.
            await self._sync_idle.wait()
            if not self.stay_connected:
                if not self._sync_complete:
                    raise BleakError("the meter still has readings to fetch")
                ok = True
                self._release()  # so the phone app can connect
                return
            ok = True
            await self._stay_connected(client, started)
        except asyncio.CancelledError:
            raise
        except (BleakError, TimeoutError, *PROTOCOL_ERRORS, PersistError) as err:
            ok = False
            level = logging.DEBUG if self._failures else logging.WARNING  # say it once
            _LOGGER.log(level, "%s: session ended early: %s", self.address, err)
        except Exception:
            ok = False
            _LOGGER.exception("%s: unexpected error in session", self.address)
        finally:
            if not ok:
                self._back_off(RETRY_BACKOFF)
            else:
                self._failures = 0
                if self._disconnected.is_set() and time.monotonic() - started < SHORT_SESSION:
                    # The meter hung up right away. Connecting again at once, over and over,
                    # is what a meter locked up after.
                    pause = min(METER_DROP_PAUSE * 2**self._drops, MAX_RETRY_BACKOFF)
                    self._drops += 1
                    self._reconnect_after = max(self._reconnect_after, time.monotonic() + pause)
                else:
                    self._drops = 0
            try:
                await self._disconnect()
            finally:
                self._set_connected(False)

    async def _stay_connected(self, client: BleakClient, started: float) -> None:
        """Hold the link for live results until the meter switches off, or until it has been
        idle for a while: holding the link keeps the meter awake."""
        self._last_activity = time.monotonic()
        while True:
            now = time.monotonic()
            if self.driver.info.live_only:
                # Letting go would lose the next blow, and does not make the meter sleep.
                wait = WATCHDOG_SECONDS
                if not self.driver.heard and not self.data.readings and now - started > LOOKALIKE_SECONDS:
                    raise BleakError("nothing heard from it; it may not be a meter")
            else:
                wait = self._last_activity + IDLE_TIMEOUT - now
                if wait <= 0:
                    # Someone picked for the next reading is about to blow: wait for them.
                    if self._sync_idle.is_set() and self._pick is None:
                        _LOGGER.debug("%s: idle for %.0f s; letting go so the meter can sleep", self.address, IDLE_TIMEOUT)
                        self._release()
                        return
                    wait = 1.0
            try:
                await asyncio.wait_for(self._disconnected.wait(), wait)
                return  # the meter ended the link (switched off or asleep)
            except TimeoutError:
                if not client.is_connected:
                    return  # the disconnect was never reported

    @callback
    def _release(self) -> None:
        """Let go and leave the meter alone while it keeps advertising (up to the hold-off);
        once it goes quiet (asleep, off, or with the app) the next advertisement reconnects."""
        self._reconnect_after = time.monotonic() + RELEASE_HOLDOFF
        self._released = True
        self._last_adv = time.monotonic()  # silence is measured from the moment HA let go

    def _on_disconnected(self, client: BleakClient) -> None:
        _LOGGER.debug("%s: disconnected", self.address)
        # Handle it now when already on the event loop (where HA's Bluetooth stack calls
        # it): deferring would let a failed attempt inside establish_connection mark the
        # next, healthy session as disconnected.
        if threading.get_ident() == self.hass.loop_thread_id:
            self._handle_disconnect(client)
        else:
            self.hass.loop.call_soon_threadsafe(self._handle_disconnect, client)

    @callback
    def _handle_disconnect(self, client: BleakClient) -> None:
        if self._client is not None and client is not self._client:
            return  # a late callback from an earlier connection
        self._disconnected.set()
        self.driver.on_disconnect()

    async def hang_up(self, why: str) -> None:
        """End the connection for a driver; the session then ends, and a new one follows."""
        _LOGGER.debug("%s: hanging up: %s", self.address, why)
        if self._client is not None:
            with contextlib.suppress(Exception):
                await self._client.disconnect()
            self._disconnected.set()

    async def _disconnect(self) -> None:
        client, self._client = self._client, None
        if client is None:
            return
        try:
            await client.disconnect()
        except Exception as err:  # noqa: BLE001 - a failed disconnect must not escape teardown
            _LOGGER.debug("%s: disconnect failed: %s", self.address, err)

    @callback
    def _set_connected(self, connected: bool) -> None:
        if self.data.connected != connected:
            self.data.connected = connected
            self.async_update_listeners()

    def track(self, coro: Coroutine[Any, Any, None], name: str) -> None:
        if self._stopping:
            coro.close()
            return
        task = self.entry.async_create_background_task(self.hass, coro, f"{DOMAIN} {name} {self.address}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ------------------------------------------------ what a driver uses
    @property
    def client(self) -> BleakClient | None:
        return self._client

    def _on_notify(self, _char: Any, data: bytearray) -> None:
        raw = bytes(data)
        received = dt_util.utcnow()  # receipt time, before any queueing
        self.log_frame("rx", raw)
        if self.driver.on_notify(raw, received) and not self._retrying:
            self._last_activity = time.monotonic()

    @callback
    def set_unsynced(self, count: int | None) -> None:
        if self.data.unsynced != count:
            self.data.unsynced = count
            self.async_update_listeners()

    async def store_in_sync(self, reading: MeterReading, newest: bool = False) -> bool:
        """Save one reading fetched during a sync (idempotent). True once it is on disk.
        Only for use inside `driver.sync()`, which runs with the sync lock held.
        `newest`: it is the last blow the meter holds."""
        return await self._store(reading, "sync", dt_util.utcnow(), newest)

    async def store_pushed(self, reading: MeterReading, source: str, received: datetime) -> bool:
        """Save one reading the meter sent by itself. True once it is on disk. If it cannot
        be saved now, it is kept and tried again."""
        self._last_activity = time.monotonic()
        if len(self._unsaved) >= MAX_UNSAVED:
            _LOGGER.error("%s: too many readings waiting to be saved; one refused", self.address)
            return False
        item = (reading, source, received)
        self._unsaved.append(item)
        return await self._save_pushed(item)

    async def _save_pushed(self, item: tuple[MeterReading, str, datetime]) -> bool:
        async with self._sync_lock:
            if not any(i is item for i in self._unsaved):
                return True  # saved while this waited its turn
            self._committed = False
            try:
                saved = await self._store(*item)
            finally:
                if self._committed:
                    self._unsaved[:] = [i for i in self._unsaved if i is not item]
        return saved

    def is_unsaved(self, reading: MeterReading) -> bool:
        """True while a reading the meter sent is being saved, or waiting to be."""
        return any(item[0] is reading for item in self._unsaved)

    async def _store(
        self, reading: MeterReading, source: str, received: datetime, newest: bool = False
    ) -> bool:
        self._begin()
        try:
            outcome, row = self._ingest(reading, source, received, newest)
        except BaseException:
            self._rollback()
            raise
        if not await self._commit([row] if outcome == NEW and row is not None else []):
            return False
        if outcome == NEW and row is not None:
            self._extend_pick(row)
        if self.driver.info.live_only:
            self.data.last_sync = dt_util.utcnow()
            self.async_update_listeners()
        return True

    # ---------------------------------------------------------------- sync
    async def _run_sync(self) -> None:
        """Run a sync, or ask the one already running to go round again. Never queues."""
        self._resync = True
        if not self._sync_idle.is_set():
            return
        self._sync_idle.clear()
        self._sync_complete = False
        try:
            while self._resync and not self._stopping:
                self._resync = False
                await self._sync()
        finally:
            self._sync_idle.set()

    async def run_sync_logged(self) -> None:
        try:
            await self._run_sync()
        except (BleakError, TimeoutError, *PROTOCOL_ERRORS, PersistError) as err:
            _LOGGER.warning("%s: sync failed: %s", self.address, err)

    async def _sync(self) -> None:
        async with self._sync_lock:
            complete = await self.driver.sync()
            self._sync_complete = complete is not False
            if complete:
                self.data.last_sync = dt_util.utcnow()
                self.async_update_listeners()
        if not self._sync_complete:
            self._schedule_retry()

    # ----------------------------------------------------------- readings
    def _trusted_time(self, measured: datetime | None, received: datetime) -> datetime | None:
        """The time the meter gave, as UTC, if it can be right. The meter has a plain wall
        clock, so the hour that repeats in autumn is read as whichever is nearer."""
        if measured is not None and measured.year >= MIN_TRUSTED_YEAR:
            ahead = timedelta(seconds=MAX_CLOCK_AHEAD)
            options = [dt_util.as_utc(measured.replace(fold=fold)) for fold in (0, 1)]
            # Not connected since the clocks went back: its clock is still an hour ahead.
            half_year_ago = (received - timedelta(days=182)).astimezone(measured.tzinfo)
            now_there = received.astimezone(measured.tzinfo)
            shift = (half_year_ago.utcoffset() or timedelta()) - (now_there.utcoffset() or timedelta())
            if shift > timedelta():
                options.append(options[0] - shift)
            for group in (options[:2], options[2:]):
                if possible := [t for t in group if t - received <= ahead]:
                    return min(possible, key=lambda t: abs(t - received))
        # A meter that sends each reading as it is taken: receipt is close enough.
        return received if measured is not None and self.driver.info.live_only else None

    def _begin(self) -> None:
        self._snapshot = list(self.data.readings)
        self._undo = []
        self._moved = []
        self._dirty = False
        self._committed = False

    def _set(self, row: StoredReading, attr: str, value: Any) -> None:
        self._undo.append((row, attr, getattr(row, attr)))
        setattr(row, attr, value)
        self._dirty = True

    def _rollback(self) -> None:
        self.data.readings[:] = self._snapshot
        for row, attr, old in reversed(self._undo):
            setattr(row, attr, old)
        self._undo = []
        self._dirty = False
        self._refresh_derived()

    def _ingest(
        self, reading: MeterReading, source: str, received: datetime, newest: bool = False
    ) -> tuple[str, StoredReading | None]:
        """Merge one reading into memory inside the current transaction (not yet saved)."""
        measured = self._trusted_time(reading.measured_at, received)
        readings = self.data.readings
        new = StoredReading(
            received_at=unique_receipt(received, {r.received_at for r in readings}),
            pef=reading.pef,
            fev1=reading.fev1,
            source=source,
            measured_at=measured.isoformat() if measured else None,
            meter_raw=reading.ident,
            person=self._person_for(measured or (received if source == "live" else None)),
            extra=dict(reading.extra) if reading.extra else None,
        )
        window = timedelta(seconds=LIVE_MATCH_WINDOW)

        if source == "live":
            # The meter's stored copy may (rarely) have been fetched just before this arrived.
            # Older ones with the same values are other blows.
            lead = timedelta(seconds=LIVE_COPY_LEAD)
            copies = [
                r
                for r in readings
                if r.source == "sync"
                and not r.paired
                and r.values == new.values
                and r.received >= self._connected_at
                and timedelta() <= received - r.received <= lead
                and (r.measured is None or abs(r.measured - received) <= lead)
            ]
            if copies:
                row = max(copies, key=lambda r: r.received)
                self._set(row, "paired", True)
                return PAIRED, row
        else:
            if any(r.has_meter_record and r.key == new.key for r in readings):
                return DUPLICATE, None
            live = [r for r in readings if r.source == "live" and not r.paired and r.values == new.values]
            # Trusted meter time: within the window of the live receipt. Untrusted: a live
            # result received recently (the copy read by the sync it triggered).
            at = measured or received
            near = [r for r in live if abs(r.received - at) <= window]
            if near:
                return PAIRED, self._pair(min(near, key=lambda r: abs(r.received - at)), new, measured)
            # The last blow the meter holds, right after a live result with the same values:
            # the same blow, and the meter's clock is off. Keep the time it arrived.
            recent = [r for r in live if self._connected_at <= r.received and received - r.received <= window]
            if newest and recent:
                return PAIRED, self._pair(max(recent, key=lambda r: r.received), new, None)
        readings.append(new)
        self._dirty = True
        return NEW, new

    def _pair(self, row: StoredReading, copy: StoredReading, measured: datetime | None) -> StoredReading:
        """The meter's stored copy of a live result: take over its identity and time."""
        self._set(row, "paired", True)
        self._set(row, "meter_raw", copy.meter_raw)
        if measured is not None:
            # The owner was worked out from the time it arrived; the time it was taken decides,
            # unless somebody chose the owner since.
            if not row.chosen and row.person != copy.person:
                self._set(row, "person", copy.person)
                self._moved.append(row)
            self._set(row, "measured_at", copy.measured_at)
        return row

    async def _commit(self, new_rows: list[StoredReading], fire_events: bool = True) -> bool:
        """Save the transaction to disk; on failure roll it back. Fires events for new rows."""
        cancelled = False
        try:
            if self._dirty:
                if (extra := len(self.data.readings) - STORED_READINGS) > 0:
                    # Drop the oldest by receipt, but never what this commit adds.
                    added = {id(r) for r in new_rows}
                    old = sorted((r for r in self.data.readings if id(r) not in added), key=lambda r: r.received)
                    drop = {id(r) for r in old[:extra]}
                    self.data.readings[:] = [r for r in self.data.readings if id(r) not in drop]
                self.data.readings.sort(key=lambda r: r.when)
                cancelled = await self._persist()
        except PersistError as err:
            _LOGGER.error("%s: could not save readings, nothing acknowledged: %s", self.address, err)
            self._rollback()
            self._schedule_retry()
            return False
        except BaseException:
            self._rollback()
            raise
        changed = bool(self._undo) or bool(new_rows)
        self._undo, self._dirty, self._committed = [], False, True
        self._refresh_derived()
        if fire_events:
            for r in new_rows:
                self.hass.bus.async_fire(EVENT_READING, self.event_data(r))
            for r in self._moved:
                self.hass.bus.async_fire(EVENT_ASSIGNED, self.event_data(r))
        self.async_update_listeners()
        if changed:
            self.hub.async_changed()
        if cancelled:
            raise asyncio.CancelledError  # but what is in memory matches the disk
        return True

    def event_data(self, r: StoredReading) -> dict[str, Any]:
        return {
            "address": self.address,
            "entry_id": self.entry.entry_id,
            "model": self.driver.info.key,
            "reading_id": r.received_at,  # names this reading in the assign_reading action
            "measured_at": r.measured_at,
            "received_at": r.received_at,
            "pef": r.pef,
            "fev1": r.fev1,
            "source": r.source,
            "person_id": r.person if self.owner_of(r) else None,
            "person": self.hub.name_of(r.person),
            "percent": self.percent_for_row(r),
            "zone": self.zone_for_row(r),
            **({"extra": r.extra} if r.extra else {}),
        }

    # ---------------------------------------------------- whose reading it is
    def _person_for(self, when: datetime | None) -> str | None:
        """Who a blow taken at this time belongs to: whoever was picked for the next reading
        then, otherwise the meter's person, if it has one. A stored record without a
        trustworthy time (None) could be from any day."""
        if when is not None:
            picks = [p for p in reversed(self._picks) if self.hub.person(p.person)]
            for p in picks:
                if p.since <= when <= p.until:
                    return p.person
            slack = timedelta(seconds=NEXT_PERSON_SLACK)
            for p in picks:
                # Not if somebody else's pick, or going back to automatic, came in between.
                before = any(q is not p and q.since < p.since and q.until > p.since - slack for q in self._picks)
                if p.since - slack <= when < p.since and not before:
                    return p.person
        return self.default_person

    @property
    def next_person(self) -> str | None:
        return self._pick.person if self._pick and self.hub.person(self._pick.person) else None

    @callback
    def set_next_person(self, person_id: str | None) -> None:
        """Pick who the next reading(s) on this meter are for; None goes back to automatic."""
        now = dt_util.utcnow()
        if self._pick is not None:
            self._pick.until = min(self._pick.until, now)
        self._pick = None
        if self._next_timer:
            self._next_timer()
            self._next_timer = None
        if person_id is not None:
            self._pick = Pick(person_id, now, now + timedelta(seconds=NEXT_PERSON_SECONDS))
            self._picks = [*self._picks, self._pick][-PICKS_KEPT:]
            self._arm_pick_timer()
            if self._released and self.stay_connected and not self.data.connected:
                # They are about to blow: be there for it, or right after it if the meter needs that.
                self._released = False
                self._reconnect_after = 0.0
                if self.data.in_range:
                    self._settle()
                    self._start_session()
        self._picks_dirty = True
        self.track(self._save_picks(), "save pick")
        self.async_update_listeners()

    @callback
    def _extend_pick(self, row: StoredReading) -> None:
        """Several blows in a row stay with the same person."""
        pick = self._pick
        if pick is not None and row.person == pick.person and pick.since <= row.when <= pick.until:
            # Counted from the blow, not from when it arrived.
            pick.until = max(pick.until, row.when + timedelta(seconds=NEXT_PERSON_SECONDS))
            self._picks_dirty = True
            self._arm_pick_timer()
            self.track(self._save_picks(), "save pick")

    @callback
    def _arm_pick_timer(self) -> None:
        if self._next_timer:
            self._next_timer()
        assert self._pick is not None

        @callback
        def _expired(_now: datetime) -> None:
            self._next_timer = None
            self._pick = None
            self.async_update_listeners()

        left = (self._pick.until - dt_util.utcnow()).total_seconds()
        self._next_timer = async_call_later(self.hass, max(left, 0), _expired)

    @callback
    def forget_person(self, person_id: str) -> None:
        """The person was removed: nothing more goes to them."""
        self._picks = [p for p in self._picks if p.person != person_id]
        self._picks_dirty = True
        if self._pick is not None and self._pick.person == person_id:
            self.set_next_person(None)

    async def _save_picks(self) -> None:
        async with self._sync_lock:
            try:
                await self._persist()
            except PersistError as err:
                # Only matters if Home Assistant restarts before the reading arrives.
                _LOGGER.debug("%s: could not save who was picked: %s", self.address, err)

    def find_reading(self, reading_id: str | None) -> StoredReading | None:
        """The reading with this id (its `received_at`), or the latest one."""
        if reading_id is None:
            return self.data.latest
        return next((r for r in self.data.readings if r.received_at == reading_id), None)

    async def async_assign(self, person_id: str | None, reading_id: str | None = None) -> StoredReading:
        """Give one reading (the latest by default) to a person, or to nobody."""
        async with self._sync_lock:
            row = self.find_reading(reading_id)
            if row is None:
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="reading_not_found")
            if row.person == person_id and row.chosen:
                return row
            moved = row.person != person_id
            self._begin()
            self._set(row, "person", person_id)
            self._set(row, "chosen", True)
            if not await self._commit([]):
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="not_saved")
        if moved:
            self.hass.bus.async_fire(EVENT_ASSIGNED, self.event_data(row))
        return row

    async def async_reassign(self, from_person: str | None, to_person: str | None) -> int:
        """Move every reading of one owner (None = nobody) to another. Returns how many."""
        async with self._sync_lock:
            if from_person is None:
                # Readings whose owner no longer exists count as unassigned (a person whose
                # entry is only disabled does exist).
                rows = [r for r in self.data.readings if self.hub.person(r.person) is None]
            else:
                rows = [r for r in self.data.readings if r.person == from_person]
            rows = [r for r in rows if r.person != to_person]
            if not rows:
                return 0
            self._begin()
            for row in rows:
                self._set(row, "person", to_person)
                self._set(row, "chosen", to_person is not None)
            if not await self._commit([]):
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="not_saved")
        return len(rows)

    @callback
    def _schedule_retry(self) -> None:
        """After a failed save or an incomplete sync, try again later."""
        if self._stopping or self._retry_timer:
            return

        @callback
        def _retry(_now: datetime) -> None:
            self._retry_timer = None
            self.track(self._retry_work(), "retry")

        self._retry_timer = async_call_later(self.hass, RETRY_BACKOFF, _retry)

    async def _retry_work(self) -> None:
        for item in list(self._unsaved):
            if not await self._save_pushed(item):
                break  # another try is scheduled
        if self.data.connected and self._sync_idle.is_set():
            self._retrying = True  # must not keep the meter awake
            try:
                await self.run_sync_logged()
            finally:
                self._retrying = False

    async def _persist(self) -> bool:
        """Atomic write that raises on failure (Store.async_save only logs errors).
        Serialising and writing run in the executor. Once begun, a write is waited for even
        if this task is cancelled; then it returns True."""
        if self.hass.is_stopping:
            raise PersistError("Home Assistant is stopping")
        data = {
            "readings": [dict(vars(r)) for r in self.data.readings],
            "picks": [p.as_dict() for p in self._picks],
        }
        path = self.hass.config.path(STORAGE_DIR, self._key)
        key = self._key

        def write() -> None:
            payload = json.dumps(
                {"version": STORAGE_VERSION, "minor_version": 1, "key": key, "data": data}
            )
            write_utf8_file_atomic(path, payload, True)

        picks_were_dirty, self._picks_dirty = self._picks_dirty, False
        self._write_future = future = self.hass.async_add_executor_job(write)
        cancelled = False
        try:
            try:
                await asyncio.shield(future)
            except asyncio.CancelledError:
                cancelled = True
                await asyncio.wait([future])
                future.result()
        except Exception as err:  # any write failure blocks acknowledgement
            self._picks_dirty = self._picks_dirty or picks_were_dirty
            if cancelled:
                raise asyncio.CancelledError from err
            raise PersistError(str(err)) from err
        return cancelled

    def _refresh_derived(self) -> None:
        self.hub.invalidate()  # people's figures depend on these readings too
        dated = [r for r in self.data.readings if r.time_known]
        self.data.latest = max(dated, key=lambda r: r.when) if dated else None
        days = int(self._opt(CONF_PB_DAYS, DEFAULT_PB_DAYS))
        if days:
            since = dt_util.utcnow() - timedelta(days=days)
            pool = [r.pef for r in dated if r.when >= since]
        else:
            pool = [r.pef for r in self.data.readings]
        self.data.pool = len(pool)
        self.data.personal_best = max(pool, default=None)

    @callback
    def refresh_from_options(self) -> None:
        self._refresh_derived()
        self.async_update_listeners()
        self.hub.async_changed()

    # ---------------------------------------------------------- diagnostics
    def log_frame(self, direction: str, raw: bytes) -> None:
        self.frames.append((dt_util.utcnow().isoformat(), direction, raw.hex(" ")))
        _LOGGER.debug("%s %s %s", self.address, direction, raw.hex(" "))

    def stored_readings_for_diagnostics(self) -> list[dict[str, Any]]:
        return [asdict(r) for r in self.data.readings[-20:]]
