"""Scenario tests: the real coordinator against a simulated meter, in a real Home Assistant core.

Run inside the Home Assistant image (it has homeassistant, bleak and bleak-retry-connector):
  docker run --rm --network none -v $PWD:/r:ro -w /r --entrypoint python \\
      ghcr.io/home-assistant/home-assistant:2026.11.3 -B tests/scenarios.py [name-filter]

The fake meter behaves like the real one (observed 2026-11-30): unsynced readings form a
queue. E1 gives its length, E2 returns the OLDEST unsynced reading whatever index is asked
(echoing that index), E3 removes the head, and an empty queue reads as ten 0xFF bytes. New
blows join the back. The fake records an error if a reading is removed (E3) that was not read
in this session or is not already on disk at that moment, if 0xEA is ever sent, or if two
commands arrive less than 140 ms apart.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import tempfile
import time
import traceback
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, ".")

from bleak.exc import BleakError
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util

from custom_components.peakflow import coordinator as C
from custom_components.peakflow.const import (
    EVENT_ASSIGNED,
    EVENT_READING,
    storage_key,
)
from custom_components.peakflow.hub import Person, get_hub
from custom_components.peakflow.meters import cmi as CMI
from custom_components.peakflow.meters import cmi_protocol as CP
from custom_components.peakflow.meters import sonmol as SONMOL
from custom_components.peakflow.sensor import PERSON_SENSORS, PersonSensor

ADDRESS = "A0:B1:C2:D3:E4:F5"
TZ = "America/Chicago"
H = bytes.fromhex
REAL_GONE_GAP = C.METER_GONE_GAP  # the harness shortens it


class Rec:
    def __init__(self, when: datetime | bytes, pef: int, fev1_ml: int):
        self.when, self.pef, self.fev1_ml = when, pef, fev1_ml

    @property
    def clock(self) -> bytes:
        w = self.when
        if isinstance(w, bytes):
            return w
        return bytes([w.year - 2000, w.month, w.day, w.hour, w.minute, w.second])

    @property
    def ident(self):
        return (self.clock.hex(), self.pef, self.fev1_ml)

    def payload(self, index: int) -> bytes:
        return index.to_bytes(2, "big") + self.clock + self.pef.to_bytes(2, "big") + self.fev1_ml.to_bytes(2, "big")


class FakeMeter:
    def __init__(self, queue: list[Rec] | None = None):
        self.queue = list(queue or [])  # oldest first; the head is queue[0]
        self.removed: list[Rec] = []
        self.sent: list[bytes] = []
        self.sent_at: list[float] = []
        self.notify = None
        self.is_connected = False
        self.on_disconnect = None
        self.coordinator = None
        self.read_this_session: set[tuple] = set()
        self.errors: list[str] = []
        self.reply_delay = 0.01
        self.drop_on: Callable[[int, int | None], bool] | None = None
        self.silent_on: Callable[[int, int | None], bool] | None = None  # apply but don't reply
        self.disconnect_raises = False
        self.fail_establish = 0
        self.stale_disconnect_during_connect = False
        self.dead_on_arrival = False
        self.connect_delay = 0.0
        self.connects = 0
        self.connect_times: list[float] = []
        self.connect_kwargs: dict = {}

    def blow(self, when: datetime, pef: int, fev1_ml: int, push: bool = True) -> None:
        self.queue.append(Rec(when, pef, fev1_ml))
        if push and self.is_connected:
            self.push_live(pef, fev1_ml)

    def push_live(self, pef: int, fev1_ml: int, delay: float = 0.05) -> None:
        frame = H("a507fa") + pef.to_bytes(2, "big") + fev1_ml.to_bytes(2, "big")
        asyncio.get_running_loop().call_later(delay, self._deliver, frame)

    def switch_off(self) -> None:
        if self.is_connected:
            self.is_connected = False
            self.on_disconnect(self)

    def on_disk(self) -> list[dict]:
        path = self.coordinator.hass.config.path(".storage", storage_key(ADDRESS))
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return json.load(f)["data"]["readings"]

    async def start_notify(self, _uuid, cb):
        self.notify = cb

    async def disconnect(self):
        was = self.is_connected
        self.is_connected = False
        if was and self.on_disconnect:
            self.on_disconnect(self)
        if self.disconnect_raises:
            raise TimeoutError("proxy did not answer")

    async def write_gatt_char(self, _uuid, data, response=False):
        if not self.is_connected:
            raise BleakError("not connected")
        data = bytes(data)
        now = time.monotonic()
        if self.sent_at and now - self.sent_at[-1] < 0.14:
            self.errors.append(f"commands {now - self.sent_at[-1]:.3f} s apart")
        self.sent.append(data)
        self.sent_at.append(now)
        if data[0] != 0xAA or data[1] != len(data):
            self.errors.append(f"bad frame {data.hex()}")
        cmd, p = data[2], data[3:]
        index = int.from_bytes(p[:2], "big") if len(p) >= 2 else None
        if cmd == 0xEA:
            self.errors.append("DELETE-ALL SENT")
            return
        if self.drop_on and self.drop_on(cmd, index):
            self.drop_on = None
            asyncio.get_running_loop().call_later(0.01, self.switch_off)
            return
        reply = None
        if cmd == 0xF1:
            reply = H("a503f1")
        elif cmd == 0xFC:
            reply = H("a509fc") + p
        elif cmd == 0xE5:
            reply = H("a503e5")
        elif cmd == 0xE1:
            reply = H("a505e1") + len(self.queue).to_bytes(2, "big")
        elif cmd == 0xE2:
            if self.queue:
                head = self.queue[0]
                self.read_this_session.add(head.ident)
                reply = H("a50fe2") + head.payload(index)  # index echoed, head returned
            else:
                reply = H("a50fe2") + index.to_bytes(2, "big") + b"\xff" * 10
        elif cmd == 0xE3:
            if self.queue:
                head = self.queue[0]
                if head.ident not in self.read_this_session:
                    self.errors.append(f"removed {head.ident}: not read this session")
                disk = {(r.get("meter_raw"), r["pef"], round(r["fev1"] * 1000)) for r in self.on_disk()}
                if head.ident not in disk:
                    self.errors.append(f"removed {head.ident}: not on disk")
                self.removed.append(self.queue.pop(0))
            reply = H("a505e3") + p
        elif cmd == 0xE4:
            reply = H("a505e40000")
        if reply is None:
            return
        if self.silent_on and self.silent_on(cmd, index):
            self.silent_on = None
            return  # applied, but the reply is lost
        asyncio.get_running_loop().call_later(self.reply_delay, self._deliver, reply)

    def _deliver(self, frame: bytes) -> None:
        if self.is_connected and self.notify:
            self.notify(None, bytearray(frame))


class Harness:
    def __init__(self, meter: FakeMeter, options: dict | None = None, seed: list[dict] | None = None,
                 storage: str | None = None, marking: bool = True, stay: bool = True,
                 model: str | None = None, settle: float = 0.0, present: bool = False):
        self.meter = meter
        self.settle_seconds = settle  # real: 20 s for the Sonmol; most scenarios skip the wait
        self.present = present  # already switched on when Home Assistant starts
        self.model = model
        self.assigned: list[dict] = []
        self.options = {"mark_synced": marking, "stay_connected": stay, **(options or {})}
        self.seed = seed
        self.storage = storage
        self.events: list[dict] = []
        self.adv_cb = None

    async def __aenter__(self):
        self.tmp = None
        if self.storage is None:
            self.tmp = tempfile.TemporaryDirectory()
            self.storage = self.tmp.name
        hass = self.hass = HomeAssistant(self.storage)
        await hass.async_start()
        await hass.config.async_set_time_zone(TZ)
        dr.async_setup(hass)
        await dr.async_load(hass)
        os.makedirs(hass.config.path(".storage"), exist_ok=True)
        if self.seed is not None:
            with open(hass.config.path(".storage", storage_key(ADDRESS)), "w") as f:  # noqa: ASYNC230
                json.dump({"version": 1, "minor_version": 1, "key": storage_key(ADDRESS),
                           "data": {"readings": self.seed}}, f)
        hass.bus.async_listen(EVENT_READING, lambda e: self.events.append(e.data))
        hass.bus.async_listen(EVENT_ASSIGNED, lambda e: self.assigned.append(e.data))
        self.entries: dict = {}  # config entries, loaded or not
        hass.config_entries = SimpleNamespace(
            async_entries=lambda _domain=None: list(self.entries.values()), async_get_entry=self.entries.get
        )
        self.entry = self.entries["x"] = SimpleNamespace(
            data={"address": ADDRESS},
            options=self.options,
            title="Sonmol",
            entry_id="x",
            async_create_background_task=lambda h, coro, name: h.async_create_background_task(coro, name),
            async_on_unload=lambda _f: None,
        )
        meter = self.meter

        async def fake_connect(_cls, _dev, _name, disconnected_callback=None, **kw):
            meter.connects += 1
            meter.connect_times.append(time.monotonic())
            meter.connect_kwargs = kw
            if meter.connect_delay:
                await asyncio.sleep(meter.connect_delay)
            if meter.fail_establish:
                meter.fail_establish -= 1
                raise BleakError("simulated connect failure")
            meter.on_disconnect = disconnected_callback
            if meter.stale_disconnect_during_connect:
                disconnected_callback(meter)
            meter.is_connected = not meter.dead_on_arrival
            meter.read_this_session = set()
            return meter

        def register_adv(_hass, cb, _address):
            self.adv_cb = cb
            return lambda: None

        self.patches = [
            patch.object(C, "establish_connection", fake_connect),
            patch.object(C.bluetooth, "async_ble_device_from_address", lambda *a, **k: object()),
            patch.object(C.bluetooth, "async_register_advertisement_callback", register_adv),
            patch.object(C.bluetooth, "async_address_present", lambda *a, **k: self.present),
            patch.object(SONMOL, "COMMAND_TIMEOUT", 0.3),
            patch.object(C, "RETRY_BACKOFF", 0.3),
            patch.object(C, "CONNECT_BACKOFF", 0.3),
            patch.object(C, "METER_DROP_PAUSE", 0.2),
            patch.object(C, "MAX_RETRY_BACKOFF", 1.2),
            patch.object(C, "IN_RANGE_SECONDS", 0.8),  # real: 15 s, well above the meter's ~6-8 s pause
            patch.object(C, "RELEASE_HOLDOFF", 3.0),
            patch.object(C, "METER_GONE_GAP", 0.9),  # real: 40 s
            patch.object(C, "IDLE_TIMEOUT", 1.0),
            patch.object(CMI, "HELLO_WAIT", 0.5),
            patch.object(CMI, "WRITE_GAP", 0.002),
        ]
        for p in self.patches:
            p.start()
        self.c = C.PeakFlowCoordinator(hass, self.entry, ADDRESS, self.model)
        self.c.driver.info = replace(self.c.driver.info, settle_seconds=self.settle_seconds)
        self.hub = get_hub(hass)
        self.hub.add_meter("x", self.c)
        meter.coordinator = self.c
        await self.c.async_load()
        await self.c.async_start()
        return self

    async def __aexit__(self, *exc):
        await self.c.async_stop()
        for p in self.patches:
            p.stop()
        await self.hass.async_stop()
        if self.tmp:
            self.tmp.cleanup()

    def advertise(self):
        self.adv_cb(SimpleNamespace(connectable=True))

    def add_person(self, person_id: str, name: str, **options) -> Person:
        entry = SimpleNamespace(entry_id=person_id, title=name, options=options, data={"kind": "person"})
        self.entries[person_id] = entry
        person = Person(self.hub, entry)
        self.hub.add_person(person)
        return person

    async def advertise_for(self, seconds: float, every: float = 0.15):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.advertise()
            await asyncio.sleep(every)

    @contextlib.contextmanager
    def in_range_for(self, seconds: float):
        with patch.object(C, "IN_RANGE_SECONDS", seconds):
            yield

    async def settle(self, seconds: float = 0.8):
        await asyncio.sleep(seconds)
        await self.hass.async_block_till_done()

    def cmds(self) -> list[int]:
        return [f[2] for f in self.meter.sent]


def local(*args) -> datetime:
    return datetime(*args)


def now_local() -> datetime:
    return dt_util.now().replace(tzinfo=None, microsecond=0)


def iso_utc(naive_local: datetime) -> str:
    return dt_util.as_utc(naive_local.replace(tzinfo=dt_util.get_time_zone(TZ))).isoformat()


def seed_row(rec: Rec, source: str = "sync") -> dict:
    return {"received_at": iso_utc(rec.when), "pef": rec.pef, "fev1": rec.fev1_ml / 1000, "source": source,
            "measured_at": iso_utc(rec.when), "meter_raw": rec.clock.hex(), "paired": False}


def queue(n: int, base: datetime | None = None, pef0: int = 573) -> list[Rec]:
    """n queued readings, oldest first (like the six seen on the real meter)."""
    base = base or local(2026, 11, 30, 23, 0, 0)
    return [Rec(base + timedelta(minutes=3 * i), pef0 + 9 * i, 5100 + 20 * i) for i in range(n)]


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)


def pefs(h) -> list[int]:
    return sorted(r.pef for r in h.c.data.readings)


# ------------------------------------------------------------------ marking mode
async def s_drain_whole_queue_in_one_sync():
    q = queue(6)
    m = FakeMeter(q)
    async with Harness(m) as h:
        h.advertise()
        await h.settle(4.0)
        check(len(m.queue) == 0 and len(m.removed) == 6, (len(m.queue), len(m.removed)))
        check(pefs(h) == sorted(r.pef for r in q), pefs(h))
        check(h.cmds().count(0xE2) == 6, f"{h.cmds().count(0xE2)} reads for 6 readings")  # one read each
        check(all(f[3:5] == b"\x00\x01" for f in m.sent if f[2] in (0xE2, 0xE3)), "asked for an index other than 1")
        check(h.cmds()[-1] == 0xE4, "did not finish with E4")
        check(len(h.events) == 6 and h.c.data.latest.pef == q[-1].pef, (len(h.events), vars(h.c.data.latest)))
        check(h.c.data.unsynced == 0 and h.c.data.connected, (h.c.data.unsynced, h.c.data.connected))
        disk = {(r["measured_at"], r["pef"]) for r in m.on_disk()}
        check(disk == {(iso_utc(r.when), r.pef) for r in q}, disk)
        check(not m.errors, m.errors)


async def s_empty_queue_still_ends_with_e4():
    m = FakeMeter([])
    async with Harness(m) as h:
        h.advertise()
        await h.settle()
        check(h.cmds() == [0xF1, 0xFC, 0xE1, 0xE4], [hex(x) for x in h.cmds()])
        check(not m.errors, m.errors)


async def s_unreadable_head_left_alone():
    q = queue(3)
    q[0].fev1_ml = 0  # implausible
    m = FakeMeter(q)
    async with Harness(m) as h:
        h.advertise()
        await h.settle(1.5)
        check(0xE3 not in h.cmds() and len(m.queue) == 3, "removed an unreadable reading")
        check(h.cmds().count(0xE2) == 1, "kept reading an unreadable head")
        check(h.c.data.connected, "session ended")


async def s_save_failure_never_removes_then_retries():
    m = FakeMeter(queue(2))
    state = {"fail": True}
    real = C.write_utf8_file_atomic

    def flaky(*a, **k):
        if state["fail"]:
            raise OSError("disk full")
        return real(*a, **k)

    with patch.object(C, "write_utf8_file_atomic", flaky):
        async with Harness(m) as h:
            h.advertise()
            await h.settle()
            check(0xE3 not in h.cmds() and h.c.data.readings == [] and not h.events, h.cmds())
            state["fail"] = False
            await h.settle(1.5)  # automatic retry while connected
            check(len(m.queue) == 0 and len(h.c.data.readings) == 2, (len(m.queue), pefs(h)))
            check(not m.errors, m.errors)


async def s_lost_ack_reply_not_retried():
    m = FakeMeter(queue(3))
    m.silent_on = lambda cmd, index: cmd == 0xE3  # first removal applied, reply lost
    async with Harness(m) as h:
        h.advertise()
        await h.settle(1.5)
        await h.settle(1.5)  # the rest follows by itself
        check(h.cmds().count(0xE3) == 3, f"{h.cmds().count(0xE3)} removals for 3 readings")
        check(len(m.queue) == 0 and len(h.c.data.readings) == 3 and len(h.events) == 3, (len(m.queue), pefs(h)))
        check(not m.errors, m.errors)


async def s_drop_mid_drain_then_reconnect():
    m = FakeMeter(queue(5))
    state = {"acks": 0}

    def drop(cmd, index):
        if cmd == 0xE3:
            state["acks"] += 1
            return state["acks"] == 3  # the link drops on the third removal (not applied)
        return False
    m.drop_on = drop
    async with Harness(m) as h:
        h.advertise()
        await h.settle(3.0)  # commands are paced: the third removal comes after ~2 s
        check(not h.c.data.connected and len(m.queue) == 3, (h.c.data.connected, len(m.queue)))
        await asyncio.sleep(0.5)
        h.advertise()
        await h.settle(2.5)
        check(len(m.queue) == 0 and len(h.c.data.readings) == 5 and len(h.events) == 5, (len(m.queue), pefs(h), len(h.events)))
        check(not m.errors, m.errors)


async def s_drop_while_reading_saves_nothing_partial():
    m = FakeMeter(queue(3))
    m.drop_on = lambda cmd, index: cmd == 0xE2
    async with Harness(m) as h:
        h.advertise()
        await h.settle()
        check(h.c.data.readings == [] and m.on_disk() == [] and len(m.queue) == 3, (pefs(h), len(m.queue)))


async def s_live_result_paired_with_stored_copy():
    m = FakeMeter([])
    async with Harness(m) as h:
        h.advertise()
        await h.settle()
        blow = now_local() - timedelta(seconds=13)
        m.blow(blow, 455, 3490)
        await h.settle(1.5)
        rows = [r for r in h.c.data.readings if r.pef == 455]
        check(len(rows) == 1 and rows[0].paired and rows[0].measured_at == iso_utc(blow), [vars(r) for r in rows])
        check([e["source"] for e in h.events] == ["live"], h.events)
        check(len(m.queue) == 0, "stored copy not removed")
        m.blow(blow + timedelta(seconds=40), 455, 3490)  # same numbers, a genuine second blow
        await h.settle(1.5)
        check(len([r for r in h.c.data.readings if r.pef == 455]) == 2 and len(h.events) == 2, [vars(r) for r in h.c.data.readings])
        check(not m.errors, m.errors)


async def s_stored_copy_before_live():
    m = FakeMeter([])
    async with Harness(m) as h:
        h.advertise()
        await h.settle()
        m.blow(now_local() - timedelta(seconds=5), 480, 4100, push=False)
        await h.c.async_sync_now()
        await h.settle()
        m.push_live(480, 4100)
        await h.settle(1.0)
        rows = [r for r in h.c.data.readings if r.pef == 480]
        check(len(rows) == 1 and rows[0].paired, [vars(r) for r in rows])
        check([e["source"] for e in h.events] == ["sync"], h.events)


async def s_ha_stopping_never_removes():
    m = FakeMeter(queue(1))
    with patch.object(HomeAssistant, "is_stopping", property(lambda self: True)):
        async with Harness(m) as h:
            h.advertise()
            await h.settle()
            check(0xE3 not in h.cmds() and len(m.queue) == 1, "removed while HA is stopping")


# ------------------------------------------------------------------ read-only mode (default)
async def s_readonly_reads_head_once_and_changes_nothing():
    q = queue(4)
    m = FakeMeter(q)
    async with Harness(m, marking=False, stay=False) as h:
        await h.advertise_for(1.0)
        check(h.cmds() == [0xF1, 0xFC, 0xE1, 0xE2, 0xE4], [hex(x) for x in h.cmds()])
        check(len(m.queue) == 4, "read-only changed the meter")
        check(pefs(h) == [q[0].pef] and len(h.events) == 1, pefs(h))
        check(not h.c.data.connected, "did not let go")
        check(not m.errors, m.errors)


async def s_default_options_drain_then_let_go():
    # Defaults: Home Assistant replaces the phone app (takes readings off the meter), and
    # lets go after syncing.
    m = FakeMeter(queue(2))
    async with Harness(m, marking=False, stay=False) as h:
        h.options.pop("mark_synced")
        h.options.pop("stay_connected")
        await h.advertise_for(1.5)
        check(h.cmds().count(0xE3) == 2 and len(m.queue) == 0, (h.cmds(), len(m.queue)))
        check(not h.c.data.connected and not m.errors, (h.c.data.connected, m.errors))


async def s_readonly_known_head_is_quiet():
    q = queue(2)
    m = FakeMeter(q)
    async with Harness(m, marking=False, stay=False, seed=[seed_row(q[0])]) as h:
        await h.advertise_for(1.0)
        check(h.cmds().count(0xE2) == 1 and not h.events and len(h.c.data.readings) == 1, (h.cmds(), h.events))


async def s_readonly_holdoff_and_power_cycle():
    m = FakeMeter(queue(1))
    async with Harness(m, marking=False, stay=False) as h:
        await h.advertise_for(0.8)
        check(m.connects == 1 and not h.c.data.connected, (m.connects, h.c.data.connected))
        await h.advertise_for(0.6)
        check(m.connects == 1, "reconnected while the meter kept advertising")
        await asyncio.sleep(1.1)  # switched off: silent longer than the gone gap
        h.advertise()  # and on again, inside the hold-off
        await h.settle()
        check(m.connects == 2, "power cycle did not end the hold-off")


async def s_release_ignores_post_disconnect_pause():
    # The real meter pauses a few seconds after a disconnect before advertising again
    # (seen 2026-12-01: HA reconnected 8 s after letting go and kept the meter awake).
    m = FakeMeter([])
    async with Harness(m, stay=True) as h:
        await h.advertise_for(0.4)
        await asyncio.sleep(1.2)  # idle: HA lets go
        check(not h.c.data.connected and m.connects == 1, (h.c.data.connected, m.connects))
        await asyncio.sleep(0.6)  # the meter's pause after a disconnect (seen up to 29 s; gone gap is 40 s)
        await h.advertise_for(0.6)  # then it advertises again, still awake
        check(m.connects == 1, "reconnected after the meter's normal post-disconnect pause")
        await asyncio.sleep(1.0)  # now it sleeps: silent longer than the gone gap
        h.advertise()  # and is switched on again
        await h.settle()
        check(m.connects == 2, "did not reconnect after the meter slept and woke")


async def s_release_then_long_silence_is_power_cycle():
    m = FakeMeter([])
    async with Harness(m, marking=False, stay=False) as h:
        await h.advertise_for(0.3)
        await asyncio.sleep(1.2)  # let go, then no advertisements at all for longer than the gone gap
        check(m.connects == 1 and not h.c.data.connected, (m.connects, h.c.data.connected))
        h.advertise()  # switched off and on: first advertisement since release, after a long silence
        await h.settle()
        check(m.connects == 2, "a power cycle right after release was ignored")


async def s_settle_leaves_the_first_blows_alone():
    # Seen 2026-12-24: connecting while someone blew left the real meter unreachable until it was switched off.
    m = FakeMeter([])
    async with Harness(m, stay=False, settle=0.7) as h:
        await h.advertise_for(0.3)
        m.blow(now_local(), 599, 4775)
        await h.advertise_for(0.2)
        check(m.connects == 0, "connected while the first blows were being taken")
        await h.settle(0.9)  # no further advertisement is needed
        check(m.connects == 1 and pefs(h) == [599] and not m.errors, (m.connects, pefs(h), m.errors))
        await h.advertise_for(0.8)
        check(m.connects == 1, "connected again while being left alone")
        await asyncio.sleep(1.1)  # off, and on again
        await h.advertise_for(0.5)
        check(m.connects == 1, "did not wait the second time")
        await h.settle(0.9)
        check(m.connects == 2, "never connected the second time")


async def s_settle_is_not_restarted_by_a_weak_signal():
    m = FakeMeter([])
    async with Harness(m, settle=1.0) as h:
        with h.in_range_for(0.1):
            started = time.monotonic()
            while time.monotonic() - started < 2.0 and not m.connects:
                h.advertise()
                await asyncio.sleep(0.3)  # out of range between every two advertisements
            check(m.connects == 1, "a weak signal put the connection off for ever")
            check(m.connect_times[0] - started >= 0.95, "did not wait")


async def s_settle_switched_off_meanwhile():
    m = FakeMeter([])
    async with Harness(m, settle=1.0) as h:
        with h.in_range_for(0.2):
            h.advertise()
            await asyncio.sleep(1.3)  # on and straight off again
            check(m.connects == 0, "tried to connect to a meter that is off")
            h.advertise()  # on again after the gone gap, but soon after the first wait ended
            await asyncio.sleep(0.1)
            check(m.connects == 0, "did not wait after a power cycle")
            await h.advertise_for(1.1)
            check(m.connects == 1, m.connects)


async def s_settle_quick_power_cycle_after_a_failure():
    # Someone with a stuck meter switches it off and straight on again, then blows.
    m = FakeMeter([])
    m.fail_establish = 99
    async with Harness(m, settle=0.3) as h:
        with h.in_range_for(0.2):
            await h.advertise_for(1.2)
            tried = m.connects
            check(tried >= 1, "never tried")
            await asyncio.sleep(0.5)  # off for less than the gone gap
            h.c._reconnect_after = 0.0  # the pause after the failure is over
            h.advertise()
            await asyncio.sleep(0.15)
            check(m.connects == tried, "did not wait after a quick power cycle")
            await h.advertise_for(0.3)
            check(m.connects == tried + 1, (m.connects, tried))


async def s_settle_sync_now_does_not_wait():
    m = FakeMeter(queue(1))
    async with Harness(m, settle=5.0) as h:
        h.advertise()
        await h.settle(0.1)
        check(m.connects == 0, "did not wait")
        await h.c.async_sync_now()
        await h.settle()
        check(m.connects == 1 and len(pefs(h)) == 1, (m.connects, pefs(h)))


async def s_settle_not_started_while_left_alone():
    # Seen 2026-12-24: after 45 idle seconds HA let go, then logged that it would connect in 20 s.
    m = FakeMeter([])
    async with Harness(m, settle=0.3) as h:
        await h.advertise_for(0.5)
        check(h.c.data.connected, "not connected")
        await asyncio.sleep(1.3)  # idle, and out of range by its last advertisement: HA lets go
        check(not h.c.data.connected and not h.c.data.in_range, (h.c.data.connected, h.c.data.in_range))
        h.advertise()  # still on
        check(h.c._settle_timer is None, "waiting to connect to a meter that is being left alone")
        await h.advertise_for(0.6)
        check(m.connects == 1, "connected to a meter that is being left alone")


async def s_settle_when_home_assistant_starts():
    m = FakeMeter(queue(1))
    async with Harness(m, settle=0.6, present=True) as h:
        await asyncio.sleep(0.3)
        check(m.connects == 0, "connected at once to a meter found on at startup")
        await h.settle(0.9)
        check(m.connects == 1 and len(pefs(h)) == 1, (m.connects, pefs(h)))


async def s_settle_after_a_pick():
    m = FakeMeter([])
    async with Harness(m, settle=0.5) as h:
        h.add_person("p1", "Alex")
        await h.advertise_for(0.8)
        check(h.c.data.connected, "not connected")
        await h.advertise_for(1.6)  # idle: HA lets go, the meter is still on
        check(m.connects == 1 and not h.c.data.connected, (m.connects, h.c.data.connected))
        h.c.set_next_person("p1")
        await h.advertise_for(0.3)
        check(m.connects == 1, "connected just as the picked person blows")
        await h.advertise_for(0.5)
        check(m.connects == 2, "never connected for the picked person")


async def s_settle_unload_while_waiting():
    m = FakeMeter([])
    async with Harness(m, settle=0.4) as h:
        h.advertise()
        await h.settle(0.1)
        await h.c.async_stop()
        await asyncio.sleep(0.6)
        check(m.connects == 0, "connected after being unloaded")


async def s_settle_real_values():
    # First blows on the real meter came 3-11 s after it appeared; its longest pause while on was 29 s.
    check(SONMOL.INFO.settle_seconds >= 15, SONMOL.INFO.settle_seconds)
    check(CMI.INFO.settle_seconds == 0, "the SpiroLink only sends readings while connected")
    check(29 < REAL_GONE_GAP < 60, REAL_GONE_GAP)


async def s_readonly_sync_now_skips_holdoff():
    m = FakeMeter(queue(1))
    async with Harness(m, marking=False, stay=False) as h:
        await h.advertise_for(0.8)
        await h.c.async_sync_now()
        await h.settle()
        check(m.connects == 2, m.connects)


async def s_idle_timeout_lets_meter_sleep():
    m = FakeMeter([])
    async with Harness(m, stay=True) as h:
        await h.advertise_for(0.5)
        check(h.c.data.connected, "not connected")
        await h.settle(0.4)
        m.blow(now_local(), 520, 4400)  # activity keeps the link
        await h.settle(0.8)
        check(h.c.data.connected and pefs(h) == [520], (h.c.data.connected, pefs(h)))
        await h.advertise_for(1.2)  # idle for longer than the timeout; display still on
        check(not h.c.data.connected and m.connects == 1, (h.c.data.connected, m.connects))
        await h.advertise_for(0.6)
        check(m.connects == 1, "reconnected while the meter was still advertising after the idle release")
        m.blow(now_local(), 530, 4500, push=False)  # blown after HA let go: waits in the queue
        await asyncio.sleep(1.1)  # the meter goes to sleep: silent longer than the gone gap
        h.advertise()  # switched on again
        await h.settle(1.5)
        check(m.connects == 2 and 530 in pefs(h) and len(m.queue) == 0, (m.connects, pefs(h), len(m.queue)))
        check(not m.errors, m.errors)


async def s_readonly_stay_connected_live():
    m = FakeMeter([])
    async with Harness(m, marking=False, stay=True) as h:
        h.advertise()
        await h.settle()
        m.blow(now_local() - timedelta(seconds=13), 561, 4760)
        await h.settle(1.0)
        check(pefs(h) == [561] and len(h.events) == 1, pefs(h))
        check(0xE3 not in h.cmds() and len(m.queue) == 1, "read-only removed the stored copy")


# ------------------------------------------------------------------ connection behaviour
async def s_connect_attempts_and_growing_backoff():
    m = FakeMeter([])
    m.fail_establish = 3
    async with Harness(m) as h:
        await h.advertise_for(3.0, every=0.05)
        check(m.connect_kwargs.get("max_attempts") == 1, m.connect_kwargs)
        gaps = [round(b - a, 2) for a, b in zip(m.connect_times, m.connect_times[1:], strict=False)]
        check(m.connects == 4 and gaps[0] >= 0.28 and gaps[1] >= 0.58 and gaps[2] >= 1.15, (m.connects, gaps))
        check(h.c.data.connected, "never connected")


async def s_advert_burst_one_session():
    m = FakeMeter([])
    m.connect_delay = 0.4
    async with Harness(m) as h:
        await h.advertise_for(0.6, every=0.01)
        await h.settle()
        check(m.connects == 1 and h.c.data.connected, (m.connects, h.c.data.connected))
        await h.advertise_for(0.3, every=0.01)
        check(m.connects == 1, "reconnected while connected")


async def s_commands_paced():
    m = FakeMeter(queue(4))
    m.reply_delay = 0.0
    async with Harness(m) as h:
        h.advertise()
        await h.settle(3.0)
        check(not [e for e in m.errors if "apart" in e], m.errors)
        check(len(m.queue) == 0, len(m.queue))


async def s_dead_on_arrival_backs_off():
    m = FakeMeter([])
    m.dead_on_arrival = True
    async with Harness(m) as h:
        h.advertise()
        await h.settle(0.1)
        h.advertise()
        await h.settle(0.1)
        check(not h.c.data.connected and m.connects == 1, (h.c.data.connected, m.connects))


async def s_stale_disconnect_event():
    m = FakeMeter([])
    m.stale_disconnect_during_connect = True
    async with Harness(m) as h:
        h.advertise()
        await h.settle(1.0)
        check(h.c.data.connected and not h.c._session.done(), "session ended on a stale disconnect")


async def s_disconnect_timeout_clears_connected():
    m = FakeMeter([])
    m.disconnect_raises = True
    async with Harness(m) as h:
        h.advertise()
        await h.settle()
        session = h.c._session
        m.switch_off()
        await h.settle()
        check(not h.c.data.connected and session.done() and session.exception() is None, "teardown failed")


async def s_drop_fails_pending_promptly():
    m = FakeMeter(queue(1))
    m.drop_on = lambda cmd, index: cmd == 0xE1
    async with Harness(m) as h:
        t = time.monotonic()
        h.advertise()
        for _ in range(40):
            await asyncio.sleep(0.02)
            if h.c._session and h.c._session.done():
                break
        check(time.monotonic() - t < SONMOL.COMMAND_TIMEOUT + 0.2, "session waited for the command timeout")


async def s_stop_during_live_write():
    m = FakeMeter([])
    real = C.write_utf8_file_atomic
    written = {"done": False}

    def slow(*a, **k):
        time.sleep(0.5)
        real(*a, **k)
        written["done"] = True

    async with Harness(m) as h:
        h.advertise()
        await h.settle()
        with patch.object(C, "write_utf8_file_atomic", slow):
            m.blow(now_local(), 450, 3900)
            await asyncio.sleep(0.15)
            await h.c.async_stop()
            check(written["done"], "stop returned while a file write was still running")
            check(all(t.done() for t in h.c._tasks), "tasks still running after stop")


async def s_in_range_expires():
    m = FakeMeter([])
    m.fail_establish = 5
    async with Harness(m) as h:
        h.advertise()
        await h.settle(0.1)
        check(h.c.data.in_range, "not in range after an advertisement")
        await h.settle(1.1)
        check(not h.c.data.in_range, "still in range long after the last advertisement")


# ------------------------------------------------------------------ data
async def s_zones_and_expected():
    q = [Rec(local(2026, 11, 30, 10, 0, 0), 700, 5000), Rec(local(2026, 11, 30, 10, 0, 1), 484, 4000),
         Rec(local(2026, 11, 30, 10, 0, 2), 300, 3000), Rec(local(2026, 11, 30, 10, 0, 3), 483, 4000)]
    m = FakeMeter(q)
    async with Harness(m, {"expected_pef": 604, "send_expected_to_meter": True}) as h:
        h.advertise()
        await h.settle(2.5)
        check(H("aa05e5025c") in m.sent, "expected PEF not sent")
        zones = {e["pef"]: e["zone"] for e in h.events}
        check(zones == {483: "yellow", 300: "red", 484: "green", 700: "green"}, zones)
        check(h.c.zone == "yellow" and h.c.percent_of_reference == 79, (h.c.zone, h.c.percent_of_reference))


async def s_personal_best_period_and_reference():
    old = Rec(local(2024, 1, 1, 8, 0, 0), 900, 6000)
    recent = Rec(now_local() - timedelta(days=2), 600, 5000)
    m = FakeMeter([])
    async with Harness(m, seed=[seed_row(old), seed_row(recent)]) as h:
        check(h.c.data.personal_best == 600, h.c.data.personal_best)
        h.entry.options = {**h.entry.options, "personal_best_days": 0}
        h.c.refresh_from_options()
        check(h.c.data.personal_best == 900, h.c.data.personal_best)


async def s_untrusted_and_invalid_clocks():
    q = [Rec(local(2000, 1, 1, 0, 1, 0), 640, 5100), Rec(local(2000, 1, 1, 0, 5, 0), 640, 5100),
         Rec(H("000000000500"), 640, 5100), Rec(now_local() + timedelta(hours=3), 610, 5000)]
    m = FakeMeter(q)
    async with Harness(m, {"set_clock": False}) as h:
        h.advertise()
        await h.settle(2.5)
        check(len(h.c.data.readings) == 4 and all(r.measured_at is None for r in h.c.data.readings), [vars(r) for r in h.c.data.readings])
        check(h.c.data.latest is None, "a reading with no trustworthy time became latest")
        check(not m.errors, m.errors)


async def s_reload_from_disk():
    m = FakeMeter(queue(3))
    with tempfile.TemporaryDirectory() as d:
        async with Harness(m, storage=d) as h:
            h.advertise()
            await h.settle(2.0)
            before = [(r.pef, r.measured_at, r.paired, r.source) for r in h.c.data.readings]
            latest, pb = h.c.data.latest.pef, h.c.data.personal_best
        async with Harness(FakeMeter([]), storage=d) as h2:
            after = [(r.pef, r.measured_at, r.paired, r.source) for r in h2.c.data.readings]
            check(after == before and (h2.c.data.latest.pef, h2.c.data.personal_best) == (latest, pb), (before, after))

# ------------------------------------------------------------------------ people
def owners(h) -> list[str | None]:
    return [r.person for r in sorted(h.c.data.readings, key=lambda r: r.when)]


async def s_person_meter_with_one_person():
    q = queue(2)
    m = FakeMeter(q)
    async with Harness(m, options={"person": "p1"}) as h:
        alex = h.add_person("p1", "Alex", expected_pef=600)
        h.advertise()
        await h.settle(2.0)
        check(owners(h) == ["p1", "p1"], owners(h))
        check({r.get("person") for r in m.on_disk()} == {"p1"}, m.on_disk())
        check([e["person"] for e in h.events] == ["Alex", "Alex"], h.events)
        check(alex.stats.count == 2 and alex.stats.latest.pef == q[-1].pef, vars(alex.stats))
        # judged against Alex's expected PEF (600), not the meter's own settings
        check(h.events[-1]["percent"] == round(q[-1].pef / 6, 1), h.events[-1])
        check(h.c.percent_of_reference == alex.percent_of_reference, (h.c.percent_of_reference, alex.percent_of_reference))


async def s_person_shared_meter_assign_after_the_blow():
    m = FakeMeter(queue(2))
    async with Harness(m) as h:
        alex, sam = h.add_person("p1", "Alex"), h.add_person("p2", "Sam")
        h.advertise()
        await h.settle(2.0)
        check(owners(h) == [None, None] and [e["person"] for e in h.events] == [None, None], (owners(h), h.events))
        check(alex.stats.count == 0 and alex.stats.latest is None, vars(alex.stats))
        row = await h.c.async_assign("p2")
        await h.settle(0.2)
        check(row is h.c.data.latest and owners(h) == [None, "p2"], owners(h))
        check([r.get("person") for r in m.on_disk()] == [None, "p2"], m.on_disk())
        check(sam.stats.count == 1 and sam.stats.latest.pef == row.pef and alex.stats.count == 0, vars(sam.stats))
        check(len(h.assigned) == 1 and h.assigned[0]["person"] == "Sam" and h.assigned[0]["reading_id"] == row.received_at, h.assigned)
        check(len(h.events) == 2, "assigning fired a new-reading event")
        # an older reading by its id, then back to nobody
        first = min(h.c.data.readings, key=lambda r: r.when)
        await h.c.async_assign("p1", first.received_at)
        await h.c.async_assign(None)
        check(owners(h) == ["p1", None] and sam.stats.count == 0 and alex.stats.count == 1, owners(h))
        check(not m.errors, m.errors)


async def s_person_picked_before_the_blow():
    old = Rec(local(2026, 11, 28, 8, 0, 0), 500, 4000)  # taken days before anyone was picked
    m = FakeMeter([old])
    async with Harness(m) as h:
        h.add_person("p1", "Alex")
        h.c.set_next_person("p1")
        h.advertise()
        await h.settle(1.5)
        check(owners(h) == [None], f"a reading from before the pick was given away: {owners(h)}")
        m.blow(now_local(), 520, 4400)  # live result, then its stored copy
        await h.settle(1.5)
        check(pefs(h) == [500, 520] and owners(h) == [None, "p1"], (pefs(h), owners(h)))
        check(h.c.data.latest.paired and h.c.next_person == "p1", vars(h.c.data.latest))
        h.c.set_next_person(None)
        m.blow(now_local() + timedelta(seconds=1), 530, 4500)  # the meter's clock has whole seconds
        await h.settle(1.5)
        check(owners(h) == [None, "p1", None], owners(h))
        check(not m.errors, m.errors)


async def s_person_pick_expires():
    m = FakeMeter([])
    with patch.object(C, "NEXT_PERSON_SECONDS", 0.5):
        async with Harness(m) as h:
            h.add_person("p1", "Alex")
            h.c.set_next_person("p1")
            await h.settle(0.8)
            check(h.c.next_person is None, "the pick did not expire")
            await h.settle(1.0)  # the meter's stamp is in whole seconds
            h.advertise()
            await h.settle(0.6)
            m.blow(now_local(), 520, 4400)
            await h.settle(1.5)
            check(owners(h) == [None], owners(h))


async def s_person_figures_are_separate():
    q = queue(4)  # 573, 582, 591, 600
    m = FakeMeter(q)
    async with Harness(m) as h:
        alex = h.add_person("p1", "Alex", expected_pef=1000, yellow_percent=70)  # all red for Alex
        sam = h.add_person("p2", "Sam", expected_pef=591)
        h.advertise()
        await h.settle(3.0)
        rows = sorted(h.c.data.readings, key=lambda r: r.when)
        await h.c.async_assign("p1", rows[0].received_at)
        await h.c.async_assign("p2", rows[1].received_at)
        await h.c.async_assign("p2", rows[2].received_at)
        check(alex.stats.personal_best == 573 and sam.stats.personal_best == 591, (alex.stats, sam.stats))
        check(alex.zone == "red" and sam.zone == "green" and sam.percent_of_reference == 100, (alex.zone, sam.zone))
        check(h.c.data.personal_best == 600, "the meter's own best should span everyone")
        # the meter's zone follows whoever owns its latest reading
        check(h.c.zone is None, h.c.zone)  # nobody's, and four readings are too few to judge by
        await h.c.async_assign("p1")
        check(h.c.zone == "red" and alex.stats.latest.pef == 600, (h.c.zone, alex.stats.latest.pef))


def second_meter(h, pefs: list[int], newest_minutes_ago: int = 1, name: str = "Other meter", days: float = 0) -> list:
    """Another loaded meter with readings of p1, the last one the newest, `days` apart."""
    t = dt_util.utcnow()
    rows = [C.StoredReading(received_at=(w := (t - timedelta(days=days * i, minutes=newest_minutes_ago + 5 * i)).isoformat()),
                            pef=p, fev1=4.4, source="live", measured_at=w, person="p1")
            for i, p in enumerate(reversed(pefs))]
    h.entries["y"] = SimpleNamespace(entry_id="y", title=name, data={"address": "y"}, options={})
    h.hub.add_meter("y", SimpleNamespace(data=SimpleNamespace(readings=rows)))
    return rows


def spread(n: int, days: int = 5) -> list[Rec]:
    """n readings, `days` days apart, the last one three weeks ago or less."""
    return [Rec(now_local() - timedelta(days=days * (n - i)), 573 + 9 * i, 5100) for i in range(n)]


async def s_person_best_is_per_meter():
    rows = [{**seed_row(r), "person": "p1"} for r in spread(5)]  # 573 ... 609 over 20 days
    top = max(r["pef"] for r in rows)
    async with Harness(FakeMeter([]), seed=rows) as h:
        alex = h.add_person("p1", "Alex")
        second_meter(h, [500, 700, 650, 600], days=6)  # long enough, but four readings are too few
        check(set(alex.stats.own_best) == {"x"} and alex.stats.personal_best == 700, vars(alex.stats))
        # low readings on a new meter must not become the standard, however many in a few days
        second_meter(h, [400, 380, 390, 385, 380, 380, 380], days=2)
        check(alex.reference_pef == top and alex.zone == "yellow", (alex.reference_pef, alex.zone))
        second_meter(h, [500, 700, 650, 600, 560], days=4)
        check(alex.stats.own_best == {"x": top, "y": 700}, alex.stats.own_best)
        check(alex.stats.latest.pef == 560 and alex.reference_pef == 700, alex.reference_pef)
        check(alex.percent_of_reference == 80 and alex.zone == "green", alex.percent_of_reference)
        # the first meter's own sensors and events use the best on that meter
        check(h.c.reference_for_row(h.c.data.latest) == (top, "personal_best"), h.c.reference_for_row(h.c.data.latest))
        last = h.c.event_data(h.c.data.latest)
        check(last["percent"] == h.c.data.latest.pef * 100 // top, last)
        check(sorted(alex.best_per_meter, key=lambda b: b["meter"]) == [
            {"meter": "Other meter", "personal_best": 700, "in_use": True},
            {"meter": "Sonmol", "personal_best": top, "in_use": True}], alex.best_per_meter)
        # an expected PEF replaces the bests on every meter
        alex.entry.options = {"expected_pef": 800}
        h.hub.async_changed()
        check(alex.reference_on("x") == alex.reference_on("y") == 800, alex.reference_on("x"))


async def s_person_no_zone_before_five_readings():
    rows = [{**seed_row(r), "person": "p1"} for r in queue(4)]
    m = FakeMeter([])
    async with Harness(m, seed=rows) as h:
        alex = h.add_person("p1", "Alex")
        h.c._opt = lambda k, d: "p1" if k == "person" else h.c.option(k, d)
        check(alex.zone is None and alex.percent_of_reference is None and alex.stats.personal_best == 600, vars(alex.stats))
        check(h.c.zone is None and h.c.event_data(h.c.data.latest)["zone"] is None, h.c.zone)
        h.advertise()
        await h.settle()
        m.blow(now_local(), 540, 4400)
        await h.settle(1.5)
        check(alex.zone == "green" and alex.percent_of_reference == 90, (alex.zone, alex.percent_of_reference))
        check(h.events[-1]["zone"] == "green" and h.events[-1]["percent"] == 90, h.events[-1])
        alex.entry.options = {"personal_best_days": 1}  # only the last blow is in the period now
        h.hub.async_changed()
        check(alex.zone is None, "judged against a single reading")


async def s_person_percent_agrees_with_zone():
    async with Harness(FakeMeter([]), seed=[{**seed_row(Rec(now_local(), 483, 4000)), "person": "p1"}]) as h:
        alex = h.add_person("p1", "Alex", expected_pef=604)  # 79.97 %
        check((alex.percent_of_reference, alex.zone) == (79, "yellow"), (alex.percent_of_reference, alex.zone))
        check(alex.recent_readings[0]["percent"] == 79, alex.recent_readings)
        alex.entry.options = {"expected_pef": 967}  # 49.95 %
        h.hub.async_changed()
        check((alex.percent_of_reference, alex.zone) == (49, "red"), (alex.percent_of_reference, alex.zone))


async def s_person_figures_without_a_loaded_meter():
    """A meter that is reloading or disabled still counts, or the best would drop."""
    rows = [{**seed_row(r), "person": "p1"} for r in spread(5)]
    async with Harness(FakeMeter([]), seed=rows) as h:
        alex = h.add_person("p1", "Alex")
        second_meter(h, [400])
        want = (609, 6, "yellow", 65)
        seen = []
        h.hub.async_listen(lambda: seen.append((alex.stats.personal_best, alex.stats.count, alex.zone, alex.percent_of_reference)))
        h.hub.async_changed()
        h.hub.remove_meter("x")  # unloaded
        h.hub.add_meter("x", h.c)  # and back
        check(seen == [want] * 3, seen)
        # starting up: this meter's entry is there, but it has not been loaded (yet)
        del h.hub.meters["x"]
        await h.hub.async_prepare()
        h.hub.async_changed()
        check(seen[-1] == want and alex.best_per_meter[0]["meter"], seen[-1])
        h.hub.forget_meter("x")  # removed for good, with its readings
        check(alex.stats.count == 1, alex.stats.count)
        h.hub.add_meter("x", h.c)


async def s_person_not_loaded_still_owns_readings():
    rows = [{**seed_row(r), "person": "p1"} for r in queue(3)]
    async with Harness(FakeMeter([]), seed=rows) as h:
        h.add_person("p1", "Alex", expected_pef=1000)
        h.add_person("p2", "Sam")
        h.hub.remove_person("p1")  # disabled, or not loaded yet
        check(h.c.zone == "yellow" and h.c.event_data(h.c.data.latest)["person"] == "Alex", h.c.zone)
        check(await h.c.async_reassign(None, "p2") == 0, "took the readings of someone whose entry is disabled")
        check(h.hub.names() == ["Sam"], h.hub.names())
        del h.entries["p1"]
        check(await h.c.async_reassign(None, "p2") == 3, "readings of someone removed are nobody's")


async def s_person_pick_covers_a_blow_that_arrives_late():
    m = FakeMeter([])
    with tempfile.TemporaryDirectory() as d:
        with patch.object(C, "NEXT_PERSON_SECONDS", 1.5):
            async with Harness(m, storage=d) as h:
                h.add_person("p1", "Alex")
                h.c.set_next_person("p1")
                await h.settle(0.2)
        # restarted; the pick has run out; two blows were taken meanwhile
        t = now_local()
        await asyncio.sleep(1.5)
        m = FakeMeter([Rec(t, 520, 4400), Rec(t + timedelta(minutes=5), 530, 4500)])
        async with Harness(m, storage=d, options={"person": "p2"}) as h:
            h.add_person("p1", "Alex")
            h.add_person("p2", "Sam")
            check(h.c.next_person is None, h.c.next_person)
            h.advertise()
            await h.settle(1.8)
            check(owners(h) == ["p1", "p2"], owners(h))


async def s_person_pick_survives_a_restart():
    with tempfile.TemporaryDirectory() as d:
        async with Harness(FakeMeter([]), storage=d) as h:
            h.add_person("p1", "Alex")
            h.c.set_next_person("p1")
            await h.settle(0.2)
        async with Harness(FakeMeter([]), storage=d) as h:
            h.add_person("p1", "Alex")
            check(h.c.next_person == "p1", h.c.next_person)


async def s_person_pick_keeps_the_link():
    m = FakeMeter([])
    async with Harness(m) as h:
        h.add_person("p1", "Alex")
        h.advertise()
        await h.settle(2.0)
        check(not h.c.data.connected, "did not let go when idle")
        h.advertise()  # still on, being left alone
        h.c.set_next_person("p1")
        await h.settle(2.2)  # well past the idle timeout
        check(h.c.data.connected and m.connects == 2, "not there for the blow of the person picked")
        h.c.set_next_person(None)
        await h.settle(1.5)
        check(not h.c.data.connected, "kept the meter awake after the pick was taken back")


async def s_person_pick_just_after_someone_elses_blow():
    m = FakeMeter([])
    async with Harness(m, options={"person": "p2"}) as h:
        h.add_person("p1", "Alex")
        h.add_person("p2", "Sam")
        h.advertise()
        await h.settle()
        m.queue.append(Rec(now_local() - timedelta(seconds=9), 500, 4000))  # Sam blew
        h.c.set_next_person("p1")  # Alex is quick
        m.push_live(500, 4000)  # and only now the result arrives
        await h.settle(1.5)
        check(owners(h) == ["p2"], owners(h))
        check([e["person"] for e in h.assigned] == ["Sam"], h.assigned)
        m.blow(now_local(), 510, 4100)
        await h.settle(1.5)
        check(owners(h) == ["p2", "p1"] and len(h.events) == 2, owners(h))


async def s_person_removed_while_picked():
    m = FakeMeter([])
    async with Harness(m, options={"person": "p2"}) as h:
        h.add_person("p1", "Alex")
        h.add_person("p2", "Sam")
        h.advertise()
        await h.settle()
        h.c.set_next_person("p1")
        h.c.forget_person("p1")
        h.hub.remove_person("p1")
        check(h.c.next_person is None, h.c.next_person)
        m.blow(now_local(), 510, 4100)
        await h.settle(1.5)
        check(owners(h) == ["p2"], owners(h))


async def s_person_recent_readings():
    rows = [{**seed_row(r), "person": "p1"} for r in queue(5)]
    rows.append({**rows[0], "measured_at": None, "meter_raw": "000000000000", "source": "sync", "pef": 999})
    async with Harness(FakeMeter([]), seed=rows) as h:
        alex = h.add_person("p1", "Alex")
        recent = alex.recent_readings
        check(len(recent) == 5 and alex.stats.count == 6, "a reading without a usable time was listed or not counted")
        check(recent[0]["meter"] == "Sonmol" and recent[0]["pef"] == h.c.data.latest.pef, recent[0])
        second_meter(h, list(range(500, 518)), name="Sonmol")  # the same name twice
        recent = alex.recent_readings
        times = [r["time"] for r in recent]
        check(len(recent) == 20 and times == sorted(times, reverse=True), times)
        check(recent[0]["pef"] == 517 and recent[0]["zone"] == "green" and recent[0]["percent"] == 84, recent[0])
        check(len(alex.best_per_meter) == 2, alex.best_per_meter)
        # listed readings can be given to someone else with their id
        sensor = PersonSensor(alex, next(d for d in PERSON_SENSORS if d.key == "readings"))
        shown = sensor.extra_state_attributes["recent"]
        mine = next(r for r in shown if r["pef"] == h.c.data.latest.pef)
        await h.c.async_assign(None, mine["reading_id"])
        check(h.c.data.latest.person is None and alex.stats.count == 23, (h.c.data.latest, alex.stats.count))


async def s_person_bulk_give_and_take_back():
    q = queue(3)
    m = FakeMeter([])
    async with Harness(m, seed=[seed_row(r) for r in q]) as h:
        alex = h.add_person("p1", "Alex")
        check(await h.c.async_reassign(None, "p1") == 3 and alex.stats.count == 3, owners(h))
        check({r.get("person") for r in m.on_disk()} == {"p1"}, m.on_disk())
        check(await h.c.async_reassign(None, "p1") == 0, "gave readings away twice")
        check(await h.c.async_reassign("p1", None) == 3 and owners(h) == [None] * 3, owners(h))
        check(not h.events, "moving stored readings fired new-reading events")


async def s_person_removed_reads_as_unassigned():
    q = queue(1)
    m = FakeMeter([])
    row = {**seed_row(q[0]), "person": "gone"}
    async with Harness(m, seed=[row]) as h:
        h.add_person("p1", "Alex")
        data = h.c.event_data(h.c.data.latest)
        check(data["person"] is None and data["person_id"] is None, data)
        check(await h.c.async_reassign(None, "p1") == 1 and owners(h) == ["p1"], owners(h))


# --------------------------------------------------------------------- SpiroLink
CMI_HEAD = "#db_sk_report_info_b1,0b1,A123456789,B8.01,9"


def signed(body: str) -> str:
    """A frame as the meter ends it: checksum and CR LF."""
    return f"{body},{CP.crc16(body.encode()):04X}\r\n"


class FakeCmi(FakeMeter):
    """A SpiroLink as seen on 2026-12-23: it says hello after
    notifications are enabled, pushes each reading, and expects an echo back. Records an
    error for a write over 20 bytes or an acknowledgement of a reading not yet on disk."""

    HELLO = "#db_sk_b1_ip,0b1,A123456789,B8.01,x,y,\r\n"
    PROPERTIES = ("read", "write-without-response", "write", "notify")
    slow = 0.0  # s a write with response takes

    def __init__(self, fragment: int | None = 20):
        super().__init__([])
        self.fragment = fragment  # bytes per notification; None = one notification per frame
        self.rx = ""
        self.frames_in: list[str] = []
        self.pushed: dict[str, int] = {}  # acknowledgement -> the PEF it stands for
        char = SimpleNamespace(properties=list(self.PROPERTIES), uuid="ffe1")
        self.services = SimpleNamespace(get_characteristic=lambda _uuid: char)

    async def start_notify(self, _uuid, cb):
        self.notify = cb
        self.push(self.HELLO)

    def push(self, text: str, delay: float = 0.02) -> None:
        data = text.encode()
        size = self.fragment or len(data)
        loop = asyncio.get_running_loop()
        for n, i in enumerate(range(0, len(data), size)):
            loop.call_later(delay + 0.005 * n, self._deliver, data[i:i + size])

    def report(self, pef, fev1, fvc="6.20", stamp: str | None = "") -> str:
        mid = [stamp or "s5", "6", "7", "8", "9", "10", "11", "12"]
        return signed(",".join([CMI_HEAD, *mid, str(pef), str(fev1), fvc, "4.1", "3.2", "1.5", "0"]))

    def blow(self, pef, fev1, **kw) -> str:
        text = self.report(pef, fev1, **kw)
        self.push(text)
        return text

    async def write_gatt_char(self, _uuid, data, response=False):
        if not self.is_connected:
            raise BleakError("not connected")
        if response:
            await asyncio.sleep(self.slow)
        data = bytes(data)
        self.sent.append(data)
        if len(data) > 20:
            self.errors.append(f"write of {len(data)} bytes")
        self.rx += data.decode()
        while "\r\n" in self.rx:
            frame, self.rx = self.rx.split("\r\n", 1)
            frame += "\r\n"
            self.frames_in.append(frame)
            is_ack = frame.startswith("#db_sk_report_info_b1")
            if is_ack and not any(r["pef"] == self.pushed.get("pef") for r in self.on_disk()):
                self.errors.append(f"acknowledged before it was on disk: {frame!r}")

    def acks(self) -> list[str]:
        return [f for f in self.frames_in if f.startswith("#db_sk_report_info_b1")]


async def s_cmi_hello_reading_and_acknowledgement():
    m = FakeCmi(fragment=20)
    async with Harness(m, model="cmi_spirolink") as h:
        h.advertise()
        await h.settle(0.5)
        check(h.c.data.connected and len(m.frames_in) == 1, (h.c.data.connected, m.frames_in))
        reply = m.frames_in[0]
        check(reply.startswith("#db_sk_b1_ip,0b1,A123456789,B8.01,x,19,1,428,3.23,3.82,0.0,0.02,0.09,1,-4.0,170.0,78,0,"), reply)
        check(reply.endswith(",0,\r\n"), reply)
        sent_time = datetime.strptime(reply.split(",")[-3], "%Y-%m-%d %H:%M:%S")
        check(abs((sent_time - now_local()).total_seconds()) < 5, f"clock sent as {sent_time}")
        stamp = now_local()
        m.pushed["pef"] = 587
        text = m.blow(587, "5.11", stamp=stamp.strftime("%Y-%m-%d %H:%M:%S"))
        await h.settle(0.5)
        r = h.c.data.latest
        check(r is not None and (r.pef, r.fev1, r.source) == (587, 5.11, "sync"), r and vars(r))
        check(r.measured_at == iso_utc(stamp) and r.extra == {"fvc": 6.2, "mef75": 4.1, "mef50": 3.2, "mef25": 1.5}, vars(r))
        check(m.acks() == [CMI_HEAD + ",11,1,0,0,0,0,\r\n"], m.acks())
        check(len(h.events) == 1 and h.events[0]["model"] == "cmi_spirolink", h.events)
        m.push(text)  # the meter sends it again: acknowledged again, stored once
        await h.settle(0.5)
        check(len(h.c.data.readings) == 1 and len(m.acks()) == 2 and len(h.events) == 1, (len(h.c.data.readings), m.acks()))
        check(not m.errors, m.errors)


async def s_cmi_diagnostics_hide_the_meters_id():
    from custom_components.peakflow.diagnostics import async_get_config_entry_diagnostics

    m = FakeCmi(fragment=20)  # cuts the id in two
    async with Harness(m, model="cmi_spirolink") as h:
        h.advertise()
        await h.settle(0.5)
        m.blow(587, "5.11", stamp=now_local().strftime("%Y-%m-%d %H:%M:%S"))
        await h.settle(0.5)
        h.c.entry.runtime_data = h.c
        d = await async_get_config_entry_diagnostics(h.c.hass, h.c.entry)
        check(d["latest"]["pef"] == 587 and d["latest"]["meter_raw"] == "**REDACTED**", d["latest"])
        for way in ("rx", "tx"):
            seen = " ".join(f["hex"] for f in d["frames"] if f["dir"] == way)
            text = bytes(int(x, 16) for x in seen.replace("**", "2a").split()).decode("latin-1")
            check("#db_sk" in text and "0b1,**********," in text and "A123456789" not in text, text)


async def s_cmi_whole_frames_without_a_timestamp():
    m = FakeCmi(fragment=None)
    async with Harness(m, model="cmi_spirolink") as h:
        h.advertise()
        await h.settle(0.5)
        m.pushed["pef"] = 450
        text = m.blow(450, "3.90")  # one notification, no time in it
        await h.settle(0.5)
        r = h.c.data.latest
        check(r is not None and r.pef == 450 and r.source == "live" and r.measured_at is None, r and vars(r))
        check(len(m.acks()) == 1, m.acks())
        m.push(text)
        await h.settle(0.5)
        check(len(h.c.data.readings) == 1 and len(m.acks()) == 2, "a resent reading was stored twice")
        m.pushed["pef"] = 460
        m.blow(460, "3.95")
        await h.settle(0.5)
        check(pefs(h) == [450, 460] and not m.errors, (pefs(h), m.errors))


async def s_cmi_read_only_never_acknowledges():
    m = FakeCmi()
    async with Harness(m, model="cmi_spirolink", marking=False) as h:
        h.advertise()
        await h.settle(0.5)
        m.blow(500, "4.20")
        await h.settle(0.5)
        check(pefs(h) == [500] and not m.acks() and len(m.frames_in) == 1, (pefs(h), m.frames_in))


async def s_cmi_unreadable_reading_not_acknowledged():
    m = FakeCmi()
    async with Harness(m, model="cmi_spirolink") as h:
        h.advertise()
        await h.settle(0.5)
        m.blow("abc", "4.20")
        m.push(signed("#db_sk_report_info_b1,0b1,A1,B8.01,9,too,short"), delay=0.3)
        await h.settle(0.7)
        check(not h.c.data.readings and not m.acks(), (h.c.data.readings, m.acks()))


async def s_cmi_save_failure_never_acknowledges():
    m = FakeCmi()
    state = {"fail": True}
    real = C.write_utf8_file_atomic

    def flaky(*a, **k):
        if state["fail"]:
            raise OSError("disk full")
        return real(*a, **k)

    with patch.object(C, "write_utf8_file_atomic", flaky):
        async with Harness(m, model="cmi_spirolink") as h:
            h.advertise()
            await h.settle(0.5)
            m.pushed["pef"] = 505
            text = m.blow(505, "4.25")
            await h.settle(0.5)
            check(not m.acks() and h.c.data.readings == [] and not h.events, (m.acks(), h.c.data.readings))
            m.push(text)  # sent again while the disk is still full
            await h.settle(0.2)
            state["fail"] = False
            await h.settle(0.7)  # saved by itself, once
            check(pefs(h) == [505] and len(h.events) == 1, (pefs(h), h.events))
            m.push(text)  # and once more: acknowledged now that it is on disk
            await h.settle(0.5)
            check(pefs(h) == [505] and len(m.acks()) == 1 and not m.errors, (pefs(h), m.acks(), m.errors))


async def s_cmi_no_hello_still_takes_readings():
    m = FakeCmi()
    m.HELLO = ""
    async with Harness(m, model="cmi_spirolink") as h:
        h.advertise()
        await h.settle(0.8)  # the wait for a hello runs out
        check(h.c.data.connected and not m.frames_in, (h.c.data.connected, m.frames_in))
        m.pushed["pef"] = 510
        m.blow(510, "4.30")
        await h.settle(0.5)
        check(pefs(h) == [510] and len(m.acks()) == 1 and not m.errors, (pefs(h), m.acks(), m.errors))


async def s_cmi_expected_pef_of_the_meters_person():
    m = FakeCmi()
    async with Harness(m, model="cmi_spirolink", options={"person": "p1", "send_expected_to_meter": True}) as h:
        h.add_person("p1", "Alex", expected_pef=610)
        h.advertise()
        await h.settle(0.5)
        check(",19,1,610,3.23," in m.frames_in[0], m.frames_in)
        m.pushed["pef"] = 505
        m.blow(505, "4.25")
        await h.settle(0.5)
        check(owners(h) == ["p1"], owners(h))


async def s_cmi_stays_connected_whatever_the_setting():
    """The SpiroLink only sends a reading as it is taken: with "Stay connected" off, HA used to
    let go 5 s after connecting, before any blow (seen on a real meter, 2026-12-03)."""
    m = FakeCmi()
    async with Harness(m, model="cmi_spirolink", stay=False) as h:
        h.advertise()
        await h.settle(1.5)  # past the hello and past the shorter idle timeout
        check(h.c.data.connected, "let go before a blow")
        m.pushed["pef"] = 505
        m.blow(505, "4.25")
        await h.settle(0.5)
        check(pefs(h) == [505] and h.c.data.connected and not m.errors, (pefs(h), h.c.data.connected, m.errors))
        await h.settle(1.5)  # long after the idle timeout other meters have
        check(h.c.data.connected and m.connects == 1, "let go while the meter was still on")
        m.is_connected = False
        m.on_disconnect(m)  # switched off
        await h.settle(0.3)
        check(not h.c.data.connected, "still shown as connected after the meter was switched off")
        h.advertise()  # and straight on again
        await h.settle(1.0)
        check(h.c.data.connected and m.connects == 2, "did not reconnect after a quick power cycle")


async def s_cmi_long_reading_in_pieces_is_checked():
    """The real frame: breath curve and checksum, in pieces that can be seconds apart."""
    def frame(pef):
        body = f"{CMI_HEAD},23,001,001,{now_local():%Y-%m-%d %H:%M:%S},1,65532,170,78,{pef},4.21,5.18,6.81,4.35,2.20,4.03,0,"
        body += "1S32" * 300
        return signed(body)

    m = FakeCmi(fragment=253)
    async with Harness(m, model="cmi_spirolink") as h:
        h.advertise()
        await h.settle(0.5)
        m.pushed["pef"] = 587
        text = frame(587)
        m.push(text[:253])
        await h.settle(0.8)
        check(not h.c.data.readings and not m.acks(), "used a reading before all of it arrived")
        m.push(text[253:])
        await h.settle(0.5)
        check(pefs(h) == [587] and len(m.acks()) == 1, (pefs(h), m.acks()))
        bad = frame(602)
        m.push(bad[:253] + bad[506:])  # one piece lost
        await h.settle(0.5)
        check(pefs(h) == [587] and len(m.acks()) == 1, "saved or acknowledged a damaged reading")
        m.pushed["pef"] = 602
        m.push(bad)  # sent again, whole this time
        await h.settle(0.5)
        check(pefs(h) == [587, 602] and len(m.acks()) == 2 and not m.errors, (pefs(h), m.errors))


async def s_cmi_answers_quickly_and_one_at_a_time():
    """Waiting for a response to every small write let answers pile up, each with an older
    time (seen on a real meter)."""
    m = FakeCmi()
    m.slow = 0.2
    async with Harness(m, model="cmi_spirolink") as h:
        h.advertise()
        await h.settle(0.5)
        check(len(m.frames_in) == 1, f"answer took too long: {m.frames_in}")

    class Slow(FakeCmi):
        PROPERTIES = ("write", "notify")

    m = Slow()
    m.slow = 0.05  # about 1.1 s an answer
    async with Harness(m, model="cmi_spirolink") as h:
        h.advertise()
        await asyncio.sleep(0.2)
        for _ in range(4):
            m.push(m.HELLO)
            await asyncio.sleep(0.15)
        await h.settle(1.8)
        check(len(m.frames_in) == 1, f"{len(m.frames_in)} answers to hellos repeated during one answer")
        m.push(m.HELLO)
        await h.settle(1.6)
        check(len(m.frames_in) == 2, "a later hello was not answered")


async def s_cmi_reading_without_checksum_refused():
    """The piece before the last one lost, comma included: what is left ends in something
    that is not a checksum."""
    m = FakeCmi(fragment=None)
    async with Harness(m, model="cmi_spirolink") as h:
        h.advertise()
        await h.settle(0.5)
        whole = m.report(505, "4.25", stamp=f"{now_local():%Y-%m-%d %H:%M:%S}")
        m.push(whole[:-10] + whole[-4:])
        await h.settle(0.5)
        check(not h.c.data.readings and not m.acks(), (h.c.data.readings, m.acks()))


async def s_cmi_sync_now_is_not_a_sync():
    m = FakeCmi()
    async with Harness(m, model="cmi_spirolink") as h:
        h.advertise()
        await h.settle(0.5)
        await h.c.async_sync_now()
        await h.settle(0.2)
        check(h.c.data.last_sync is None, "claimed a sync that fetched nothing")
        m.pushed["pef"] = 505
        m.blow(505, "4.25")
        await h.settle(0.5)
        check(h.c.data.last_sync is not None, "a reading arrived but no sync time")


async def s_cmi_lookalike_is_let_go():
    m = FakeCmi()
    m.HELLO = ""
    with patch.object(C, "WATCHDOG_SECONDS", 0.2), patch.object(C, "LOOKALIKE_SECONDS", 0.8):
        async with Harness(m, model="cmi_spirolink") as h:
            h.advertise()
            await h.settle(1.6)
            check(not h.c.data.connected, "held on to something that never said anything")
        # nor does something unreadable make it a meter
        async with Harness(m, model="cmi_spirolink") as h:
            h.advertise()
            await h.settle(0.6)
            m.push(signed("#db_sk_report_info_b1,0b1,A1,B8.01,9,too,short"))
            await h.settle(1.0)
            check(not h.c.data.connected, "held on after an unreadable message")
        # one that has sent readings before is a meter, however quiet
        async with Harness(m, model="cmi_spirolink", seed=[seed_row(queue(1)[0])]) as h:
            h.advertise()
            await h.settle(1.6)
            check(h.c.data.connected, "let go of a real meter")
            m.is_connected = False  # and a drop that nobody reported is noticed
            await h.settle(0.5)
            check(not h.c.data.connected, "still shown as connected")


# ------------------------------------------------------------------ review findings
async def s_late_reply_never_removes_an_unread_reading():
    """An answer that comes after its read was given up, however much later, must not count
    for a read of the next reading."""
    q = queue(3)
    m = FakeMeter(q)
    real = m.write_gatt_char
    state = {"reads": 0, "link": 0}

    async def write(uuid, data, response=False):
        if bytes(data)[2] == 0xE2:
            state["reads"] += 1
            if state["reads"] == 1:
                m.silent_on = lambda _c, _i: True  # not answered in time ...
                state["link"] = m.connects
            elif m.connects == state["link"] and m.removed:
                m._deliver(H("a50fe2") + q[0].payload(1))  # ... but once the next is asked for
        await real(uuid, data, response)

    m.write_gatt_char = write
    async with Harness(m) as h:
        await h.advertise_for(4.5)
        check(len(m.queue) == 0 and pefs(h) == [r.pef for r in q] and not m.errors, (pefs(h), m.errors))
        check(m.connects == 2 and h.cmds().count(0xE4) >= 2, (m.connects, "ended without E4"))


async def s_reading_counted_before_it_is_there():
    """Seen on the real meter on 2026-12-23: connecting right as a blow ended, E1 said one
    reading and E2 gave ten 0xFF bytes; half a second later the reading was there."""
    m = FakeMeter(queue(1))
    real = m.write_gatt_char
    state = {"empty": 2}

    async def write(uuid, data, response=False):
        if bytes(data)[2] == 0xE2 and state["empty"]:
            state["empty"] -= 1
            held, m.queue = m.queue, []
            await real(uuid, data, response)
            m.queue = held
        else:
            await real(uuid, data, response)

    m.write_gatt_char = write
    async with Harness(m) as h:
        h.advertise()
        await h.settle(3.0)
        check(pefs(h) == [573] and not m.queue and not m.errors, (pefs(h), m.errors))


async def s_removal_without_effect_is_not_repeated_endlessly():
    m = FakeMeter(queue(1))

    class Stuck(list):
        def pop(self, _i=0):
            return self[0]  # answers the removal, but keeps the reading

    m.queue = Stuck(m.queue)
    async with Harness(m) as h, _patched(SONMOL, "REMOVE_AGAIN", 60):
        h.advertise()
        await h.settle(2.5)
        check(h.cmds().count(0xE3) == 1, f"{h.cmds().count(0xE3)} removals of one reading")


def _patched(obj, name, value):
    class P:
        async def __aenter__(self):
            self.p = patch.object(obj, name, value)
            self.p.start()

        async def __aexit__(self, *exc):
            self.p.stop()
    return P()


async def s_timeout_is_not_a_finished_sync():
    m = FakeMeter(queue(2))
    real = m.write_gatt_char
    state = {"silent": True}

    async def write(uuid, data, response=False):
        if state["silent"] and bytes(data)[2] == 0xE2:
            m.silent_on = lambda _c, _i: True
        await real(uuid, data, response)

    m.write_gatt_char = write
    async with Harness(m, stay=False) as h:
        h.advertise()
        await h.settle(1.8)
        check(h.c.data.last_sync is None and not h.c._released, "gave up on the readings still on the meter")
        state["silent"] = False
        await h.advertise_for(3.0)
        check(len(m.queue) == 0 and h.c.data.last_sync is not None, (len(m.queue), h.c.data.last_sync))


async def s_full_disk_lets_the_meter_sleep():
    m = FakeMeter(queue(1))

    def full(*_a, **_k):
        raise OSError("disk full")

    with patch.object(C, "write_utf8_file_atomic", full):
        async with Harness(m) as h:
            h.advertise()
            await h.settle(3.0)
            check(not h.c.data.connected and h.c.data.last_sync is None, (h.c.data.connected, h.c.data.last_sync))
            check(len(m.queue) == 1 and 0xE3 not in h.cmds(), "removed an unsaved reading")


async def s_meter_hanging_up_is_not_hammered():
    m = FakeMeter([])
    async with Harness(m) as h:
        end = time.monotonic() + 3.0
        while time.monotonic() < end:
            h.advertise()
            if h.c.data.connected:
                await asyncio.sleep(0.6)
                m.switch_off()
            await asyncio.sleep(0.05)
        check(m.connects <= 4, f"{m.connects} connections in 3 s")


async def s_live_result_with_the_meters_clock_off():
    m = FakeMeter([])
    async with Harness(m, {"set_clock": False}) as h:
        h.advertise()
        await h.settle()
        m.blow(now_local() - timedelta(minutes=37), 455, 3490)  # its clock is 37 minutes slow
        await h.settle(1.5)
        check(len(h.c.data.readings) == 1 and len(h.events) == 1, [vars(r) for r in h.c.data.readings])
        late = (dt_util.utcnow() - h.c.data.latest.when).total_seconds()
        check(late < 10, f"dated {late:.0f} s ago")
        # an older blow with the same numbers still in the queue is another reading
        m.queue.append(Rec(now_local() - timedelta(hours=20), 470, 3600))
        m.blow(now_local(), 470, 3600)
        await h.settle(2.0)
        check(pefs(h) == [455, 470, 470] and not m.queue, pefs(h))
        old = min(h.c.data.readings, key=lambda r: r.when)
        check(dt_util.utcnow() - old.when > timedelta(hours=19), "the older blow was dated today")


async def s_readonly_same_numbers_twice():
    m = FakeMeter([Rec(now_local() - timedelta(seconds=14), 450, 3500)])
    async with Harness(m, marking=False) as h:
        h.advertise()
        await h.settle(0.8)
        m.push_live(450, 3500)  # a second blow right after it that happens to give the same numbers
        await h.settle(0.6)
        check(pefs(h) == [450, 450] and len(h.events) == 2, pefs(h))


async def s_pick_does_not_reach_back_into_automatic():
    async with Harness(FakeMeter([]), options={"person": "p3"}) as h:
        h.add_person("p1", "Alex")
        h.add_person("p2", "Sam")
        t = dt_util.utcnow()
        def at(s):
            return t + timedelta(seconds=s)
        h.c._picks = [C.Pick("p1", at(0), at(60)), C.Pick("p2", at(63), at(663))]
        got = [h.c._person_for(at(s)) for s in (-6, -3, 30, 61, 64, 700)]
        check(got == ["p3", "p1", "p1", "p3", "p2", "p3"], got)


async def s_pick_is_extended_from_the_blow():
    t = now_local()
    m = FakeMeter([Rec(t - timedelta(minutes=8), 500, 4000), Rec(t + timedelta(minutes=5), 510, 4100)])
    async with Harness(m, options={"person": "p2"}) as h:
        h.add_person("p1", "Alex")
        h.add_person("p2", "Sam")
        h.c.set_next_person("p1")
        h.c._pick.since = dt_util.utcnow() - timedelta(minutes=9)
        h.c._pick.until = dt_util.utcnow() + timedelta(minutes=1)
        h.advertise()
        await h.settle(1.5)
        # the first blow, fetched now, keeps the pick until 2 minutes from now, not 10
        check(owners(h) == ["p1", "p2"], owners(h))


async def s_chosen_owner_is_not_corrected():
    m = FakeMeter([])
    async with Harness(m, options={"person": "p2"}, marking=False) as h:
        h.add_person("p1", "Alex")
        h.add_person("p2", "Sam")
        h.c.set_next_person("p1")
        t = dt_util.utcnow()
        for chosen, pef in ((True, 500), (False, 510)):
            await h.c.store_pushed(SONMOL.MeterReading(pef=pef, fev1=4.0), "live", t)
            if chosen:
                await h.c.async_assign("p1")  # yes, this one is Alex's
            # the meter says it was taken before Alex was picked
            await h.c.store_pushed(SONMOL.MeterReading(pef=pef, fev1=4.0, ident=str(pef),
                                                       measured_at=t - timedelta(seconds=40)), "sync", t)
        await h.settle(0.1)
        got = {r.pef: r.person for r in h.c.data.readings}
        check(got == {500: "p1", 510: "p2"} and len(h.assigned) == 1, (got, h.assigned))


async def s_last_pick_is_saved_on_unload():
    real = C.write_utf8_file_atomic

    def slow(*a, **k):
        time.sleep(0.2)
        return real(*a, **k)

    with tempfile.TemporaryDirectory() as d, patch.object(C, "write_utf8_file_atomic", slow):
        for picks, want in ((["p1"], "p1"), (["p1", None], None), ([None, "p1"], "p1")):
            async with Harness(FakeMeter([]), storage=d) as h:
                h.add_person("p1", "Alex")
                for p in picks:
                    h.c.set_next_person(p)
                    await asyncio.sleep(0.05)  # the first is being written
            async with Harness(FakeMeter([]), storage=d) as h:
                h.add_person("p1", "Alex")
                check(h.c.next_person == want, (picks, h.c.next_person))


async def s_unload_during_a_write_keeps_memory_and_disk_equal():
    real = C.write_utf8_file_atomic

    def slow(*a, **k):
        time.sleep(0.3)
        return real(*a, **k)

    m = FakeMeter([])
    async with Harness(m) as h:
        with patch.object(C, "write_utf8_file_atomic", slow):
            h.c.track(_push(h, 700), "live")
            await asyncio.sleep(0.1)
            await h.c.async_stop()
        check(pefs(h) == [700] and [r["pef"] for r in m.on_disk()] == [700], (pefs(h), m.on_disk()))
        await h.hass.async_block_till_done()  # the listener runs in the executor
        check(not h.c._unsaved and len(h.events) == 1, "would be stored twice after a reload")


async def _push(h, pef, received=None):
    await h.c.store_pushed(SONMOL.MeterReading(pef=pef, fev1=4.0), "live", received or dt_util.utcnow())


async def s_unsaved_readings_survive_a_reload():
    def full(*_a, **_k):
        raise OSError("disk full")

    async with Harness(FakeMeter([])) as h:
        with patch.object(C, "write_utf8_file_atomic", full), patch.object(C, "MAX_UNSAVED", 2):
            for pef in (500, 510, 520):  # one more than fits: refused, not silently dropped
                await _push(h, pef)
            await h.c.async_stop()
        h.hub.remove_meter("x")
        again = C.PeakFlowCoordinator(h.hass, h.entry, ADDRESS)
        await again.async_load()
        h.hub.add_meter("x", again)
        await again.async_start()
        await h.settle(0.8)
        check(sorted(r.pef for r in again.data.readings) == [500, 510], again.data.readings)
        await again.async_stop()


async def s_cmi_burst_is_limited():
    m = FakeCmi(fragment=None)
    async with Harness(m, model="cmi_spirolink") as h:
        h.advertise()
        await h.settle(0.5)
        frames = "".join(m.report(400 + i, "4.00") for i in range(30))
        m.push(frames)
        await h.settle(1.0)
        check(len(h.c.data.readings) == CMI.MAX_AT_ONCE, len(h.c.data.readings))


async def s_clocks_going_back():
    tz = dt_util.get_time_zone(TZ)
    utc = dt_util.UTC
    async with Harness(FakeMeter([])) as h:
        def trusted(wall, received):
            return h.c._trusted_time(datetime(*wall, tzinfo=tz), datetime(*received, tzinfo=utc))
        # 2026-11-01 01:15 happens twice: 06:15 UTC (summer time) and 07:15 UTC
        check(trusted((2026, 11, 1, 1, 15), (2026, 11, 1, 6, 15, 13)) == datetime(2026, 11, 1, 6, 15, tzinfo=utc), "first")
        check(trusted((2026, 11, 1, 1, 15), (2026, 11, 1, 7, 15, 13)) == datetime(2026, 11, 1, 7, 15, tzinfo=utc), "second")
        # on 3 November the meter's clock still shows summer time: 14:00 for 13:00 (19:00 UTC)
        check(trusted((2026, 11, 3, 14, 0), (2026, 11, 3, 19, 0, 5)) == datetime(2026, 11, 3, 19, 0, tzinfo=utc), "stale")
        check(trusted((2026, 11, 3, 18, 0), (2026, 11, 3, 19, 0, 5)) is None, "hours ahead is no summer time")
        check(trusted((2026, 7, 3, 15, 0), (2026, 7, 3, 19, 0, 5)) is None, "an hour ahead in summer is wrong")


async def s_trimming_keeps_the_new_reading():
    rows = [seed_row(Rec(now_local() + timedelta(days=30 + i), 500 + i, 4000)) for i in range(3)]
    for r in rows:
        r["measured_at"] = None  # received while Home Assistant's clock was a month ahead
    with patch.object(C, "STORED_READINGS", 3):
        m = FakeMeter([Rec(now_local(), 640, 5000)])
        async with Harness(m, seed=rows) as h:
            h.advertise()
            await h.settle(1.0)
            check(pefs(h) == [501, 502, 640] and not m.errors, (pefs(h), m.errors))


async def s_reading_ids_are_unique():
    async with Harness(FakeMeter([]), seed=[seed_row(queue(1)[0])] * 2) as h:
        t = dt_util.utcnow()
        for pef in (500, 510):
            await h.c.store_pushed(SONMOL.MeterReading(pef=pef, fev1=4.0), "live", t)
        ids = [r.received_at for r in h.c.data.readings]
        check(len(set(ids)) == 4, ids)


async def s_last_sync_survives_a_restart():
    from homeassistant.components.sensor import SensorExtraStoredData

    from custom_components.peakflow import sensor as S

    then = dt_util.utcnow().replace(microsecond=0) - timedelta(days=2)
    desc = next(d for d in S.SENSORS if d.key == "last_sync")

    async def add(c, saved):
        e = S.LastSyncSensor(c, desc)
        e.hass, e.entity_id = c.hass, "sensor.last_sync"
        e.async_write_ha_state = lambda: None  # no entity platform here to write to

        async def saved_data():
            return saved

        with patch.object(e, "async_get_last_sensor_data", saved_data):
            await e.async_added_to_hass()
        return e

    async with Harness(FakeMeter([])) as h:
        # Through the same JSON form Home Assistant keeps on disk
        saved = SensorExtraStoredData.from_dict(json.loads(json.dumps(SensorExtraStoredData(then, None).as_dict())))
        check((await add(h.c, None)).native_value is None, "made up a time")
        check((await add(h.c, saved)).native_value == then, h.c.data.last_sync)
        h.advertise()
        await h.settle(0.8)
        newer = h.c.data.last_sync
        check(newer > then, newer)
        check((await add(h.c, saved)).native_value == newer, "an old saved time replaced a newer sync")


SCENARIOS = [v for k, v in sorted(globals().items()) if k.startswith("s_")]


async def main() -> int:
    flt = sys.argv[1] if len(sys.argv) > 1 else ""
    chosen = [s for s in SCENARIOS if flt in s.__name__]
    failed = 0
    # The scenarios run in real time. A first session loads modules, which would delay the first scenario.
    async with Harness(FakeMeter(queue(1))) as h:
        h.advertise()
        await h.settle(1.5)
    for scen in chosen:
        try:
            await asyncio.wait_for(scen(), 60)
            print(f"PASS {scen.__name__}")
        except Exception:  # noqa: BLE001
            failed += 1
            print(f"FAIL {scen.__name__}")
            traceback.print_exc()
    print(f"{len(chosen) - failed}/{len(chosen)} scenarios passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
