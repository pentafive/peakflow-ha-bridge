"""Protocol tests with frames as a real meter sends and accepts them."""

from __future__ import annotations

import importlib.util
import pathlib
import sys
from datetime import datetime, timezone

import pytest

# Load the protocol module directly so these tests need no Home Assistant install.
_spec = importlib.util.spec_from_file_location(
    "peakflow_protocol",
    pathlib.Path(__file__).parents[1] / "custom_components" / "peakflow" / "meters" / "sonmol_protocol.py",
)
P = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = P  # dataclasses look the module up while building classes
_spec.loader.exec_module(P)

H = bytes.fromhex


# --- commands
def test_commands_are_exact():
    assert P.hello() == H("aa04f101")
    assert P.set_clock(datetime(2026, 11, 30, 19, 55, 27)) == H("aa09fc1a0b1e13371b")
    assert P.expected_pef(604) == H("aa05e5025c")
    assert P.unsynced_count() == H("aa03e1")
    assert P.read_record(2) == H("aa05e20002")
    assert P.ack_record(2) == H("aa05e30002")
    assert P.end_sync() == H("aa03e4")


def test_delete_all_cannot_be_built():
    with pytest.raises(P.ProtocolError):
        P.build(0xEA)


@pytest.mark.parametrize("bad", [0, -1, 1001])
def test_expected_pef_range(bad):
    with pytest.raises(P.ProtocolError):
        P.expected_pef(bad)


# --- replies the meter sent
def test_live_results():
    r = P.parse_live(P.parse(H("a507fa01c40d99")))
    assert (r.pef, r.fev1, r.measured_at) == (452, 3.481, None)
    r = P.parse_live(P.parse(H("a507fa01ae0ce4")))
    assert (r.pef, r.fev1) == (430, 3.300)


def test_records():
    tz = timezone.utc  # noqa: UP017 - keeps the suite runnable on Python 3.10
    r = P.parse_record(P.parse(H("a50fe200011a0102081e0f01c40d99")), tz)
    assert r.index == 1
    assert r.measured_at == datetime(2026, 1, 2, 8, 30, 15, tzinfo=tz)
    assert (r.pef, r.fev1) == (452, 3.481)
    r = P.parse_record(P.parse(H("a50fe200021a0103091b0a01cc0db8")), tz)
    assert r.index == 2
    assert r.measured_at == datetime(2026, 1, 3, 9, 27, 10, tzinfo=tz)
    assert (r.pef, r.fev1) == (460, 3.512)


def test_record_with_unset_clock_keeps_values():
    r = P.parse_record(P.parse(H("a50fe2000100000000000001c40d 99".replace(" ", ""))), None)
    assert r.measured_at is None
    assert r.pef == 452


def test_count_and_acks():
    assert P.parse_count(P.parse(H("a505e10001"))) == 1
    assert P.parse_count(P.parse(H("a505e10000"))) == 0
    assert P.parse_index(P.parse(H("a505e30002")), P.Cmd.ACK_RECORD) == 2
    assert P.parse(H("a503f1")) == P.Reply(cmd=0xF1, payload=b"")
    assert P.parse(H("a509fc1a0b1e13371b")).payload == H("1a0b1e13371b")


@pytest.mark.parametrize(
    "frame",
    ["", "a5", "aa04f101", "a5ff e1".replace(" ", ""), "a502e1"],
)
def test_bad_frames(frame):
    with pytest.raises(P.ProtocolError):
        P.parse(H(frame))


def test_wrong_command_rejected():
    with pytest.raises(P.ProtocolError):
        P.parse_count(P.parse(H("a507fa01c40d99")))


@pytest.mark.parametrize("payload", ["0000148f", "0257 0000".replace(" ", ""), "ffff148f"])
def test_implausible_live_rejected(payload):
    with pytest.raises(P.ProtocolError):
        P.parse_live(P.Reply(cmd=0xFA, payload=H(payload)))


# --- boundaries and guards (round-1 review: surviving mutants)
@pytest.mark.parametrize(
    "cmd,payload",
    [(0xEA, b""), (0xEA, b"\x00"), (0x1EA, b""), (0x99, b""), (P.Cmd.LIVE_RESULT, b""), (P.Cmd.PUSH_E6, b"")],
)
def test_only_allowed_commands_build(cmd, payload):
    with pytest.raises(P.ProtocolError):
        P.build(cmd, payload)


def test_no_helper_can_emit_delete_all():
    frames = [P.hello(), P.unsynced_count(), P.end_sync()]
    frames += [P.read_record(i) for i in range(0, 0x10000, 97)]
    frames += [P.ack_record(i) for i in range(0, 0x10000, 97)]
    frames += [P.expected_pef(v) for v in range(1, 1001)]
    assert all(f[0] == 0xAA and f[2] != 0xEA and f[1] == len(f) for f in frames)
    assert 0xEA not in {c.value for c in P.Cmd}


def test_frame_length_cap():
    with pytest.raises(P.ProtocolError):
        P.build(P.Cmd.HELLO, bytes(18))
    assert len(P.build(P.Cmd.HELLO, bytes(17))) == 20


@pytest.mark.parametrize("year", [1999, 2256])
def test_set_clock_year_bounds(year):
    with pytest.raises(P.ProtocolError):
        P.set_clock(datetime(year, 1, 1))


def test_set_clock_local_fields():
    assert P.set_clock(datetime(2000, 1, 2, 3, 4, 5)) == H("aa09fc000102030405")


@pytest.mark.parametrize("index", [-1, 0x10000])
def test_index_bounds(index):
    with pytest.raises(P.ProtocolError):
        P.read_record(index)
    with pytest.raises(P.ProtocolError):
        P.ack_record(index)


def test_index_uses_both_bytes():
    assert P.read_record(0x0123) == H("aa05e20123")
    assert P.ack_record(0x0123) == H("aa05e30123")


def test_parse_honours_length_byte():
    assert P.parse(H("a503f1ffff")).payload == b""
    assert P.parse(H("a505e10102ff")).payload == H("0102")


def test_count_uses_both_bytes():
    assert P.parse_count(P.parse(H("a505e10102"))) == 258


def test_reply_index():
    assert P.reply_index(P.parse(H("a505e30102"))) == 0x0102
    assert P.reply_index(P.parse(H("a504e301"))) is None


def test_record_and_live_check_command_and_length():
    with pytest.raises(P.ProtocolError):
        P.parse_record(P.parse(H("a50ffa00011a0102081e0f01c40d99")), None)  # wrong command
    with pytest.raises(P.ProtocolError):
        P.parse_record(P.Reply(cmd=0xE2, payload=H("00011a0102081e0f01c40d")), None)  # 11 bytes
    with pytest.raises(P.ProtocolError):
        P.parse_live(P.parse(H("a507e201c40d99")))  # wrong command


@pytest.mark.parametrize(
    "pef,fev1_ml,ok",
    [(1000, 5000, True), (1001, 5000, False), (500, 10000, True), (500, 10001, False), (1, 1, True)],
)
def test_reading_bounds(pef, fev1_ml, ok):
    payload = pef.to_bytes(2, "big") + fev1_ml.to_bytes(2, "big")
    record = H("00011a0102081e0f") + payload
    for parse, reply in (
        (P.parse_live, P.Reply(cmd=0xFA, payload=payload)),
        (lambda r: P.parse_record(r, None), P.Reply(cmd=0xE2, payload=record)),
    ):
        if ok:
            r = parse(reply)
            assert (r.pef, r.fev1) == (pef, fev1_ml / 1000)
        else:
            with pytest.raises(P.ProtocolError):
                parse(reply)


def test_expected_pef_upper_bound():
    assert P.expected_pef(1000) == H("aa05e503e8")


def test_record_keeps_raw_clock_bytes():
    r = P.parse_record(P.parse(H("a50fe2000100000000050001c40d 99".replace(" ", ""))), None)
    assert r.measured_at is None and r.clock == H("000000000500")
    r = P.parse_record(P.parse(H("a50fe200011a0102081e0f01c40d99")), None)
    assert r.clock == H("1a0102081e0f")


def test_empty_record():
    assert P.is_empty_record(P.parse(H("a50fe2000300000000000000000000")))
    assert not P.is_empty_record(P.parse(H("a50fe200011a0102081e0f01c40d99")))


def test_all_ff_record_is_empty():
    # what a real meter answers for slots it doesn't serve
    assert P.is_empty_record(P.parse(H("a50fe20001ffffffffffffffffffff")))
