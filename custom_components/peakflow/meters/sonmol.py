"""Driver for HCF-* meters (Sonmol SMPF-2S). Verified on a real meter.

The meter keeps unsynced readings in a queue: E1 gives its length, E2 always returns the
oldest (whatever index is asked for), E3 removes it. So:
- read-only: read the head once (the only reading the meter will show);
- marking: read the head, save it, remove it, repeat until the queue is empty.
Either way finish with E4, and keep traffic minimal: a meter that
was flooded with reads and reconnects locked up until it was power-cycled.

Rules that keep the user's data safe:
- A reading is on disk before the meter is told to remove it.
- A removal is never retried: if it was applied but its reply lost, the head is already a
  different reading.
- Replies carry nothing that ties them to a request. After a read that got no answer in time,
  a late one could pass for the next reading, and that one would be removed without having been
  read. So the connection is ended there; a new one starts without old replies.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import datetime

from bleak.exc import BleakError
from homeassistant.util import dt as dt_util

from ..const import (
    COMMAND_RETRIES,
    COMMAND_TIMEOUT,
    CONF_SEND_EXPECTED,
    CONF_SET_CLOCK,
    DEFAULT_SEND_EXPECTED,
    DEFAULT_SET_CLOCK,
    MAX_RECORDS_PER_SYNC,
    MIN_COMMAND_GAP,
)
from . import sonmol_protocol as P
from .base import MeterDriver, MeterReading, ModelInfo

_LOGGER = logging.getLogger(__name__)

REMOVE_AGAIN = 10.0  # s before a reading that is still there after its removal is removed again

INFO = ModelInfo(
    key="sonmol_smpf2s",
    manufacturer="Sonmol",
    model="SMPF-2S",
    title="Sonmol",
    service_uuid="00008100-0000-1000-8000-00805f9b34fb",
    notify_uuid="00008200-0000-1000-8000-00805f9b34fb",
    write_uuid="00008200-0000-1000-8000-00805f9b34fb",
    verified=True,
    # A connection attempt that overlapped a blow left the real meter believing it was connected: silent, Bluetooth
    # icon on, until it was switched off (2026-12-24). First blows came 3-11 s after it appeared.
    settle_seconds=20.0,
)


def _to_reading(r: P.Reading) -> MeterReading:
    return MeterReading(
        pef=r.pef, fev1=r.fev1, measured_at=r.measured_at, ident=r.clock.hex() if r.clock else None
    )


class SonmolDriver(MeterDriver):
    info = INFO

    def __init__(self, link) -> None:
        super().__init__(link)
        self._cmd_lock = asyncio.Lock()
        self._pending: dict[int, tuple[asyncio.Future[P.Reply], Callable[[P.Reply], bool] | None]] = {}
        self._last_command = 0.0
        self._not_ready = False  # the last read found the reading counted, but not there yet
        self._in_doubt = False  # a read went unanswered on this connection
        self._removed: dict[tuple, float] = {}  # readings removed on this connection, and when

    # ----------------------------------------------------------- commands
    def on_notify(self, raw: bytes, received: datetime) -> bool:
        address = self.link.address
        try:
            reply = P.parse(raw)
        except P.ProtocolError as err:
            _LOGGER.debug("%s: %s", address, err)
            return False
        if reply.cmd == P.Cmd.LIVE_RESULT:
            self.link.track(self._handle_live(reply, received), "live result")
            return True
        if reply.cmd == P.Cmd.PUSH_E6:
            _LOGGER.debug("%s: meter pushed E6 %s", address, reply.payload.hex(" "))
            return True
        pending = self._pending.get(reply.cmd)
        if pending is None:
            return True
        fut, accept = pending
        if fut.done():
            return True
        if accept is not None and not accept(reply):
            _LOGGER.debug("%s: ignoring stale reply %s", address, raw.hex(" "))
            return True
        fut.set_result(reply)
        return True

    def on_disconnect(self) -> None:
        self._removed.clear()
        self._in_doubt = False
        for fut, _accept in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(BleakError("disconnected"))
                fut.exception()  # mark it retrieved; the waiter (if any) re-raises it

    async def _command(
        self, frame: bytes, accept: Callable[[P.Reply], bool] | None = None, retries: int = COMMAND_RETRIES
    ) -> P.Reply:
        """Send one frame and wait for the matching reply (same command code, and
        `accept(reply)` if given)."""
        cmd = frame[2]
        link = self.link
        async with self._cmd_lock:
            for attempt in range(retries + 1):
                client = link.client
                if client is None or not client.is_connected:
                    raise BleakError("not connected")
                gap = MIN_COMMAND_GAP - (time.monotonic() - self._last_command)
                if gap > 0:
                    await asyncio.sleep(gap)  # give the meter a moment between commands
                # Only now: a late reply during the pause is not the answer to this frame.
                fut: asyncio.Future[P.Reply] = link.hass.loop.create_future()
                self._pending[cmd] = (fut, accept)
                try:
                    self._last_command = time.monotonic()
                    link.log_frame("tx", frame)
                    await client.write_gatt_char(INFO.write_uuid, frame, response=False)
                    return await asyncio.wait_for(fut, COMMAND_TIMEOUT)
                except TimeoutError:
                    _LOGGER.debug("%s: no reply to %s (attempt %d)", link.address, frame.hex(" "), attempt + 1)
                finally:
                    self._pending.pop(cmd, None)
        raise TimeoutError(f"no reply to {frame.hex(' ')}")

    @staticmethod
    def _index_is(index: int) -> Callable[[P.Reply], bool]:
        return lambda reply: P.reply_index(reply) == index

    async def handshake(self) -> None:
        link = self.link
        await self._command(P.hello())
        if link.option(CONF_SET_CLOCK, DEFAULT_SET_CLOCK):
            await self._command(P.set_clock(dt_util.now()))
        if link.option(CONF_SEND_EXPECTED, DEFAULT_SEND_EXPECTED) and link.expected_pef:
            await self._command(P.expected_pef(link.expected_pef))

    def _parse_record(self, index: int, reply: P.Reply) -> P.Reading | None:
        address = self.link.address
        try:
            reading = P.parse_record(reply, dt_util.get_default_time_zone())
        except P.ProtocolError as err:
            _LOGGER.warning("%s: skipping unreadable record %d (%s)", address, index, err)
            return None
        if reading.index != index:
            _LOGGER.warning("%s: record %d answered as %s; skipped", address, index, reading.index)
            return None
        return reading

    async def _ack(self, index: int) -> None:
        # Never retried: if the first one was applied but its reply lost, the position may
        # already hold a different record. A timeout ends the round; the next starts afresh.
        await self._command(P.ack_record(index), self._index_is(index), retries=0)

    async def _query_count(self) -> int:
        count = P.parse_count(await self._command(P.unsynced_count()))
        self.link.set_unsynced(count)
        return count

    # ---------------------------------------------------------------- sync
    async def sync(self) -> bool:
        try:
            if self.link.mark_synced:
                return await self._drain_queue()
            return await self._read_head_only()
        finally:
            await self._end_sync()
            if self._in_doubt:
                await self.link.hang_up("a read was not answered")

    async def _read_head(self) -> P.Reading | None:
        """The oldest unsynced reading, or None if the meter serves none (empty or
        unreadable). Raises TimeoutError if the meter doesn't answer."""
        try:
            reply = await self._command(P.read_record(1), self._index_is(1), retries=0)
        except TimeoutError:
            self._in_doubt = True
            raise
        self._not_ready = P.is_empty_record(reply)
        if self._not_ready:
            return None
        return self._parse_record(1, reply)

    async def _read_head_only(self) -> bool:
        count = await self._query_count()
        if count == 0:
            return True
        try:
            reading = await self._read_head()
        except TimeoutError:
            return False
        if reading is None:
            return not self._not_ready
        return await self.link.store_in_sync(_to_reading(reading), newest=count == 1)

    async def _drain_queue(self) -> bool:
        for _ in range(MAX_RECORDS_PER_SYNC):
            count = await self._query_count()
            if count == 0:
                return True
            try:
                reading = await self._read_head()
            except TimeoutError:
                return False
            if reading is None and self._not_ready:
                # Counted, but not written yet: seen when connecting right as a blow ended.
                _LOGGER.debug("%s: the oldest reading is not there yet; trying again later", self.link.address)
                return False
            if reading is None:
                # The count says there is one, but the head is unreadable. Leave
                # it alone rather than remove something we couldn't save.
                _LOGGER.warning("%s: oldest unsynced reading is unreadable; left on the meter", self.link.address)
                return True
            ident = (reading.clock, reading.pef, reading.fev1)
            if time.monotonic() - self._removed.get(ident, -REMOVE_AGAIN) < REMOVE_AGAIN:
                # The removal did nothing. Don't keep asking.
                _LOGGER.debug("%s: got a reading just removed; trying again later", self.link.address)
                return False
            if not await self.link.store_in_sync(_to_reading(reading), newest=count == 1):
                return False  # not saved: never remove it from the meter
            self._removed[ident] = time.monotonic()
            try:
                # The head only changes when we remove it (new blows join the back), so
                # this removes exactly the reading just saved. Never retried.
                await self._ack(1)
            except TimeoutError:
                return False
        return False

    async def _end_sync(self) -> None:
        client = self.link.client
        if client is None or not client.is_connected:
            return
        try:
            await self._command(P.end_sync(), retries=0)
        except (BleakError, TimeoutError):
            pass

    async def _handle_live(self, reply: P.Reply, received: datetime) -> None:
        try:
            reading = P.parse_live(reply)
        except P.ProtocolError as err:
            _LOGGER.warning("%s: %s", self.link.address, err)
            return
        if not await self.link.store_pushed(_to_reading(reading), "live", received):
            return
        # In marking mode, collect and remove the stored copy too (it carries the meter's
        # own timestamp).
        if self.link.mark_synced:
            await self.link.run_sync_logged()
