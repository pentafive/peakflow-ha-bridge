"""Driver for the CMI Health SpiroLink (model B1).

Verified on a real meter. It answers the meter's hello (which also sets its clock), takes each reading
the meter pushes, and acknowledges it once it is on disk (only with "Mark readings as synced" on).
Nothing here asks the meter for anything, so "Sync now" has nothing to fetch.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime

from bleak.exc import BleakError
from homeassistant.util import dt as dt_util

from ..const import CONF_SEND_EXPECTED, DEFAULT_SEND_EXPECTED
from . import cmi_protocol as P
from .base import MeterDriver, MeterReading, ModelInfo

_LOGGER = logging.getLogger(__name__)

INFO = ModelInfo(
    key="cmi_spirolink",
    manufacturer="CMI Health",
    model="SpiroLink",
    title="SpiroLink",
    service_uuid="0000ffe0-0000-1000-8000-00805f9b34fb",
    notify_uuid="0000ffe1-0000-1000-8000-00805f9b34fb",
    write_uuid="0000ffe1-0000-1000-8000-00805f9b34fb",
    verified=True,
    live_only=True,
    has_lookalikes=True,
)

HELLO_WAIT = 5.0  # s to wait for the meter's hello before carrying on without it
WRITE_GAP = 0.03  # s between writes
RESEND_WINDOW = 120.0  # s within which an identical reading without a timestamp is a resend
MAX_AT_ONCE = 10  # readings being saved at the same time; a real meter sends one


class CmiDriver(MeterDriver):
    info = INFO

    def __init__(self, link) -> None:
        super().__init__(link)
        self._asm = P.Assembler()
        self._write_lock = asyncio.Lock()
        self._hello_done = asyncio.Event()
        self._answering = False
        self._last_report: tuple[str, float, MeterReading] | None = None
        self._saving = 0
        self._meter_ids: set[bytes] = set()

    # ------------------------------------------------------------ receiving
    def on_notify(self, raw: bytes, received: datetime) -> bool:
        for frame in self._asm.feed(raw):
            self._on_frame(frame, received)
        return True

    def secrets(self) -> set[bytes]:
        return self._meter_ids

    def on_disconnect(self) -> None:
        if self._asm.pending:
            _LOGGER.debug("%s: disconnected in the middle of a message", self.link.address)
        self._asm.reset()
        self._hello_done.clear()
        self.heard = False

    def _on_frame(self, text: str, received: datetime) -> None:
        fields = P.split(text)
        kind = P.tag(fields)
        if len(fields) > 2 and fields[2].strip():
            self._meter_ids.add(fields[2].strip().encode("latin-1"))
        _LOGGER.debug("%s: frame %r", self.link.address, text)
        if not P.is_complete(text):
            # Never save or acknowledge a damaged reading.
            _LOGGER.warning("%s: message arrived incomplete or damaged; ignored: %.200r", self.link.address, text)
        elif kind == P.HELLO:
            self.heard = True
            # The meter repeats its hello every 3 s until it is answered. One answer at a
            # time: a queue of them would go out late and set its clock back.
            if not self._answering:
                self._answering = True
                self.link.track(self._answer_hello(fields), "hello")
        elif kind == P.REPORT:
            if self._saving >= MAX_AT_ONCE:
                _LOGGER.warning("%s: too many readings at once; ignored one", self.link.address)
                return
            self._saving += 1
            self.link.track(self._on_report(fields, text, received), "reading")
        else:
            _LOGGER.debug("%s: ignoring %s", self.link.address, kind or "an empty frame")

    # -------------------------------------------------------------- sending
    def _with_response(self) -> bool:
        """Write without response where the meter allows it. Waiting for a response to each
        of the 20 or so small writes made one answer take 5 s and more through a proxy."""
        try:
            char = self.link.client.services.get_characteristic(INFO.write_uuid)
            return "write-without-response" not in char.properties
        except Exception:  # noqa: BLE001 - unknown: ask for a response
            return True

    async def _send(self, text: str) -> None:
        async with self._write_lock:
            response = self._with_response()
            for data in P.writes(text):
                client = self.link.client
                if client is None or not client.is_connected:
                    raise BleakError("not connected")
                self.link.log_frame("tx", data)
                await client.write_gatt_char(INFO.write_uuid, data, response=response)
                await asyncio.sleep(WRITE_GAP)

    async def _answer_hello(self, fields: list[str]) -> None:
        link = self.link
        pef = P.DEFAULT_PEF
        if link.option(CONF_SEND_EXPECTED, DEFAULT_SEND_EXPECTED) and link.expected_pef:
            pef = link.expected_pef
        try:
            await self._send(P.build_hello_reply(fields, dt_util.now().replace(tzinfo=None), pef=pef))
        except (BleakError, TimeoutError, P.ProtocolError) as err:
            _LOGGER.warning("%s: could not answer the meter's hello: %s", link.address, err)
            return
        finally:
            self._answering = False
        self._hello_done.set()

    def _log_services(self) -> None:
        """What the meter offers, for working out how a real one behaves."""
        if not _LOGGER.isEnabledFor(logging.DEBUG):
            return
        for service in getattr(self.link.client, "services", None) or ():
            for char in service.characteristics:
                _LOGGER.debug(
                    "%s: service %s characteristic %s %s", self.link.address, service.uuid, char.uuid, char.properties
                )

    async def handshake(self) -> None:
        self._log_services()
        try:
            await asyncio.wait_for(self._hello_done.wait(), HELLO_WAIT)
        except TimeoutError:
            # Unknown whether every firmware says hello; readings may still arrive.
            _LOGGER.info("%s: no hello from the meter within %.0f s; carrying on", self.link.address, HELLO_WAIT)

    # ------------------------------------------------------------- readings
    async def _on_report(self, fields: list[str], text: str, received: datetime) -> None:
        try:
            await self._save_report(fields, text, received)
        finally:
            self._saving -= 1

    async def _save_report(self, fields: list[str], text: str, received: datetime) -> None:
        link = self.link
        try:
            report = P.parse_report(fields)
        except P.ProtocolError as err:
            # Never acknowledge what could not be read.
            _LOGGER.warning("%s: unreadable reading left unacknowledged (%s): %r", link.address, err, text)
            return
        self.heard = True
        now = time.monotonic()
        resend = (
            report.measured_at is None
            and self._last_report is not None
            and self._last_report[0] == text
            and now - self._last_report[1] < RESEND_WINDOW
        )
        if resend:
            if link.is_unsaved(self._last_report[2]):
                return  # being saved, or waiting for the disk: not acknowledged yet
        else:
            if report.measured_at is not None:
                # The meter's own time: the same record is never saved twice.
                reading = MeterReading(
                    pef=report.pef,
                    fev1=report.fev1,
                    measured_at=report.measured_at.replace(tzinfo=dt_util.get_default_time_zone()),
                    ident=report.ident,
                    extra=report.extra,
                )
                source = "sync"
            else:
                # No time in the frame: when it arrived stands in for when it was taken.
                reading = MeterReading(pef=report.pef, fev1=report.fev1, extra=report.extra)
                source = "live"
            # Remembered before saving: sent again meanwhile, it is still the same reading.
            self._last_report = (text, now, reading)
            if not await link.store_pushed(reading, source, received):
                return  # not saved yet: never acknowledge it
        if link.mark_synced:
            try:
                await self._send(P.build_ack(fields))
            except (BleakError, TimeoutError, P.ProtocolError) as err:
                _LOGGER.debug("%s: acknowledgement not sent: %s", link.address, err)
