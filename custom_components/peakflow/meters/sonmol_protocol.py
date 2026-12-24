"""Wire protocol for HCF-* Bluetooth peak-flow meters (sold as Sonmol SMPF-2S).

Pure Python, no Home Assistant imports, so it can be unit tested on its own.

Frames go both ways through one GATT characteristic (0x8200 in service 0x8100):
  phone -> meter: AA <len> <cmd> <payload...>   (write without response)
  meter -> phone: A5 <len> <cmd> <payload...>   (notification)
<len> is the length of the whole frame. There is no checksum. Numbers are big-endian.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, tzinfo
from enum import IntEnum

TX_HEADER = 0xAA
RX_HEADER = 0xA5


class Cmd(IntEnum):
    """Command codes. The same code is used in the meter's reply."""

    HELLO = 0xF1
    SET_CLOCK = 0xFC
    EXPECTED_PEF = 0xE5
    UNSYNCED_COUNT = 0xE1
    READ_RECORD = 0xE2
    ACK_RECORD = 0xE3
    END_SYNC = 0xE4
    LIVE_RESULT = 0xFA  # pushed by the meter about 13 s after a blow
    PUSH_E6 = 0xE6  # pushed by the meter; meaning unknown, ignored


# 0xEA erases every reading stored on the meter. This integration must never be able to
# send it, so frames are built from an allow-list of the commands it actually uses rather
# than a deny-list.
FORBIDDEN_COMMANDS = frozenset({0xEA})
ALLOWED_COMMANDS = frozenset(
    {
        Cmd.HELLO,
        Cmd.SET_CLOCK,
        Cmd.EXPECTED_PEF,
        Cmd.UNSYNCED_COUNT,
        Cmd.READ_RECORD,
        Cmd.ACK_RECORD,
        Cmd.END_SYNC,
    }
)

MAX_PEF = 1000  # L/min; anything above is not a real reading
MAX_FEV1_ML = 10000


class ProtocolError(ValueError):
    """A frame could not be built or understood."""


@dataclass(frozen=True)
class Reply:
    """One frame received from the meter."""

    cmd: int
    payload: bytes


@dataclass(frozen=True)
class Reading:
    """One blow."""

    pef: int  # L/min
    fev1: float  # litres
    measured_at: datetime | None  # meter clock; None for live results or an invalid date
    index: int | None = None  # record index on the meter, for synced records
    clock: bytes = b""  # the six raw clock bytes of a stored record, valid date or not


def build(cmd: int, payload: bytes = b"") -> bytes:
    """Build a phone -> meter frame."""
    if cmd in FORBIDDEN_COMMANDS or cmd not in ALLOWED_COMMANDS:
        raise ProtocolError(f"command 0x{cmd:x} is not allowed")
    length = 3 + len(payload)
    if length > 20:  # one ATT write at the default MTU of 23
        raise ProtocolError("frame too long")
    return bytes([TX_HEADER, length, cmd]) + payload


def hello() -> bytes:
    return build(Cmd.HELLO, b"\x01")


def set_clock(now: datetime) -> bytes:
    if not 2000 <= now.year <= 2255:
        raise ProtocolError("year out of range")
    return build(
        Cmd.SET_CLOCK,
        bytes([now.year - 2000, now.month, now.day, now.hour, now.minute, now.second]),
    )


def expected_pef(value: int) -> bytes:
    if not 0 < value <= MAX_PEF:
        raise ProtocolError("expected PEF out of range")
    return build(Cmd.EXPECTED_PEF, value.to_bytes(2, "big"))


def unsynced_count() -> bytes:
    return build(Cmd.UNSYNCED_COUNT)


def read_record(index: int) -> bytes:
    return build(Cmd.READ_RECORD, _index(index))


def ack_record(index: int) -> bytes:
    return build(Cmd.ACK_RECORD, _index(index))


def end_sync() -> bytes:
    return build(Cmd.END_SYNC)


def _index(index: int) -> bytes:
    if not 0 <= index <= 0xFFFF:
        raise ProtocolError("record index out of range")
    return index.to_bytes(2, "big")


def parse(data: bytes | bytearray) -> Reply:
    """Parse one meter -> phone frame."""
    data = bytes(data)
    if len(data) < 3 or data[0] != RX_HEADER:
        raise ProtocolError(f"not a meter frame: {data.hex(' ')}")
    length = data[1]
    if length < 3 or length > len(data):
        raise ProtocolError(f"bad length {length} in {data.hex(' ')}")
    return Reply(cmd=data[2], payload=data[3:length])


def parse_count(reply: Reply) -> int:
    _expect(reply, Cmd.UNSYNCED_COUNT, 2)
    return int.from_bytes(reply.payload[:2], "big")


def parse_live(reply: Reply) -> Reading:
    _expect(reply, Cmd.LIVE_RESULT, 4)
    return _reading(reply.payload[0:2], reply.payload[2:4], None, None)


def parse_record(reply: Reply, tz: tzinfo | None) -> Reading:
    """Parse an E2 reply: index(2) Y M D h m s(6) PEF(2) FEV1_mL(2)."""
    _expect(reply, Cmd.READ_RECORD, 12)
    p = reply.payload
    index = int.from_bytes(p[0:2], "big")
    y, mo, d, h, mi, s = p[2:8]
    try:
        measured_at: datetime | None = datetime(2000 + y, mo, d, h, mi, s, tzinfo=tz)
    except ValueError:
        measured_at = None  # meter clock never set, or a garbled record
    return _reading(p[8:10], p[10:12], measured_at, index, bytes(p[2:8]))


def reply_index(reply: Reply) -> int | None:
    """The record index an E2/E3 reply echoes, or None if the payload is too short."""
    if len(reply.payload) < 2:
        return None
    return int.from_bytes(reply.payload[:2], "big")


def is_empty_record(reply: Reply) -> bool:
    """An E2 reply for an empty slot: past the last record the meter will serve.

    The real meter answers with all-0xFF clock and values for slots it doesn't serve
    (including readings already synced); an all-zero PEF and FEV1 is treated the same way.
    """
    if reply.cmd != Cmd.READ_RECORD or len(reply.payload) < 12:
        return False
    body = reply.payload[2:12]
    return body == b"\xff" * 10 or reply.payload[8:12] == bytes(4)


def parse_index(reply: Reply, cmd: Cmd) -> int:
    _expect(reply, cmd, 2)
    return int.from_bytes(reply.payload[:2], "big")


def _reading(pef_b: bytes, fev1_b: bytes, measured_at, index, clock: bytes = b"") -> Reading:
    pef = int.from_bytes(pef_b, "big")
    fev1_ml = int.from_bytes(fev1_b, "big")
    if not 0 < pef <= MAX_PEF or not 0 < fev1_ml <= MAX_FEV1_ML:
        raise ProtocolError(f"implausible reading pef={pef} fev1_ml={fev1_ml}")
    return Reading(pef=pef, fev1=fev1_ml / 1000, measured_at=measured_at, index=index, clock=clock)


def _expect(reply: Reply, cmd: Cmd, min_len: int) -> None:
    if reply.cmd != cmd:
        raise ProtocolError(f"expected 0x{cmd:02x}, got 0x{reply.cmd:02x}")
    if len(reply.payload) < min_len:
        raise ProtocolError(f"short 0x{cmd:02x} payload: {reply.payload.hex(' ')}")
