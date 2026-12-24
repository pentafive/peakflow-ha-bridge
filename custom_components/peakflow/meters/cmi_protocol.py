"""Wire protocol of the CMI Health SpiroLink (model B1).

Pure Python, no Home Assistant imports, so it can be unit tested on its own.

Checked against a real meter (firmware V2.05, 2026-12-23).

One GATT characteristic (0xFFE1 in service 0xFFE0) carries text both ways. A frame is
comma-separated ASCII, starts with "#db_sk" and ends with CR LF. The meter's frames carry a
checksum as their last field; ours do not. A reading is about 1,300 bytes, because it
includes the breath curve, and arrives in several notifications. We write a frame one field at a time, at
most 20 bytes a write.

  meter -> us   #db_sk_b1_ip,...            hello, pushed after connecting
  us -> meter   <hello minus its last two fields>,19,1,<pef>,<fev1>,<fvc>,0.0,0.02,0.09,
                <sex>,<age>,<height>,78,0,<yyyy-MM-dd HH:mm:ss>,0,CRLF
                                            predicted values and the current time
  meter -> us   #db_sk_report_info_b1,...   one reading; fields 13..18 are
                                            PEF, FEV1, FVC, MEF75, MEF50, MEF25;
                                            field 8 is when it was taken, 21 the curve
  us -> meter   <the reading's first five fields>,11,1,<g1>,<g2>,<g3>,0,CRLF
                                            acknowledgement with three grade digits
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime

PREFIX = "#db_sk"
HELLO = "#db_sk_b1_ip"
REPORT = "#db_sk_report_info_b1"
SOUND = "#db_sk_b1_sound"
TERMINATOR = "\r\n"
MAX_WRITE = 20  # bytes per GATT write
MAX_BUFFER = 8192  # a frame that never ends is dropped

# The meter's advertised name is one letter and nine digits.
_NAME = re.compile(r"[A-Za-z]\d{9}")
_CODE = re.compile(r"[0-9A-F]{4}")
_STAMP = re.compile(r"(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})")

# The "predicted" values sent to the meter when there are no user details (they go with
# sex 1, age -4.0, height 170.0).
DEFAULT_PEF = 428
DEFAULT_FEV1 = 3.23
DEFAULT_FVC = 3.82
DEFAULT_SEX = 1
DEFAULT_AGE = -4.0
DEFAULT_HEIGHT = 170.0

MAX_PEF = 1200  # L/min; anything above is not a real reading
MAX_FEV1 = 10.0  # litres


class ProtocolError(ValueError):
    """A frame could not be built or understood."""


def is_meter_name(name: str | None) -> bool:
    return bool(name) and _NAME.fullmatch(name) is not None


def split(text: str) -> list[str]:
    """Split a frame into fields. Trailing empty fields are dropped; a trailing CR LF stays as a field of its own."""
    fields = text.split(",")
    while fields and fields[-1] == "":
        fields.pop()
    return fields


class Assembler:
    """Rebuilds frames from notifications.

    A frame ends at CR LF. If its end got lost, it is cut off where the next "#db_sk" starts
    (see `is_complete`).
    """

    def __init__(self) -> None:
        self._buf = ""

    @property
    def pending(self) -> bool:
        return bool(self._buf)

    def reset(self) -> None:
        self._buf = ""

    def feed(self, data: bytes) -> list[str]:
        self._buf += data.decode("latin-1")
        frames: list[str] = []
        while True:
            start = self._buf.find(PREFIX)
            if start < 0:
                # Nothing that can start a frame; keep a tail that may be a split prefix.
                i = self._buf.rfind("#")
                self._buf = self._buf[i:] if i >= 0 and len(self._buf) - i < len(PREFIX) else ""
                break
            if start:
                self._buf = self._buf[start:]
            end = self._buf.find(TERMINATOR)
            nxt = self._buf.find(PREFIX, len(PREFIX))
            if end >= 0 and (nxt < 0 or end < nxt):
                cut = end + len(TERMINATOR)
            elif nxt >= 0:
                cut = nxt
            else:
                break
            frames.append(self._buf[:cut])
            self._buf = self._buf[cut:]
        if len(self._buf) > MAX_BUFFER:
            self._buf = ""
        return frames


def crc16(data: bytes) -> int:
    """CRC-16/XMODEM: polynomial 0x1021, starting at 0."""
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else crc << 1
    return crc


def is_complete(text: str) -> bool:
    """True if all of a frame from the meter arrived: it has its CR LF, and the checksum in
    its last field fits. A reading must have a checksum; another frame without one is given
    the benefit of the doubt."""
    if not text.endswith(TERMINATOR):
        return False
    body, _, code = text.removesuffix(TERMINATOR).rpartition(",")
    if _CODE.fullmatch(code) is None:
        return tag(split(text)) != REPORT
    return crc16(body.encode("latin-1")) == int(code, 16)


def tag(fields: list[str]) -> str:
    return fields[0].strip() if fields else ""


def _num(value: float) -> str:
    """A number the way the meter expects it: always with a decimal part."""
    return str(float(value))


def build_hello_reply(
    hello_fields: list[str],
    now: datetime,
    pef: int = DEFAULT_PEF,
    fev1: float = DEFAULT_FEV1,
    fvc: float = DEFAULT_FVC,
) -> str:
    """The answer to the meter's hello: predicted values and the current local time
    (which is how the meter's clock gets set)."""
    if tag(hello_fields) != HELLO:
        raise ProtocolError(f"not a hello: {hello_fields[:1]}")
    if len(hello_fields) < 3:
        raise ProtocolError(f"hello has only {len(hello_fields)} fields")
    head = "".join(f"{f}," for f in hello_fields[:-2])
    return (
        f"{head}19,1,{int(pef)},{_num(fev1)},{_num(fvc)},0.0,0.02,0.09,"
        f"{DEFAULT_SEX},{_num(DEFAULT_AGE)},{_num(DEFAULT_HEIGHT)},78,0,"
        f"{now:%Y-%m-%d %H:%M:%S},0,{TERMINATOR}"
    )


@dataclass(frozen=True)
class Report:
    """One reading as the meter sent it."""

    pef: int  # L/min
    fev1: float  # litres
    extra: dict[str, float]  # fvc, mef75, mef50, mef25 where the meter gave a number
    measured_at: datetime | None  # naive local time, if a timestamp was found in the frame
    ident: str  # the fields before the values: what tells this reading from another


def _float(text: str) -> float | None:
    try:
        value = float(text.strip())
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def parse_report(fields: list[str]) -> Report:
    if tag(fields) != REPORT:
        raise ProtocolError(f"not a reading: {fields[:1]}")
    if len(fields) < 15:
        raise ProtocolError(f"reading has only {len(fields)} fields")
    pef, fev1 = _float(fields[13]), _float(fields[14])
    if pef is None or fev1 is None:
        raise ProtocolError(f"reading without numbers: pef={fields[13]!r} fev1={fields[14]!r}")
    if not 0.5 < pef <= MAX_PEF or not 0 < fev1 <= MAX_FEV1:
        raise ProtocolError(f"implausible reading pef={pef} fev1={fev1}")
    extra: dict[str, float] = {}
    for index, name in ((15, "fvc"), (16, "mef75"), (17, "mef50"), (18, "mef25")):
        value = _float(fields[index]) if index < len(fields) else None
        if value is not None:
            extra[name] = value
    measured = None
    for field in fields[5:13]:  # where a timestamp is expected, if the meter sends one
        m = _STAMP.search(field)
        if m:
            try:
                measured = datetime(*(int(g) for g in m.groups()))
            except ValueError:
                measured = None
            break
    return Report(
        pef=round(pef), fev1=fev1, extra=extra, measured_at=measured, ident=",".join(fields[1:13])
    )


def _ratio(a: float, b: float) -> float:
    """Division without an exception for a zero divisor."""
    if b == 0:
        return math.nan if a == 0 else math.copysign(math.inf, a)
    return a / b


def grades(pef: float, fev1: float, fvc: float) -> tuple[str, str, str]:
    """The three grade digits that go in the acknowledgement."""
    p = pef / 659.0
    g1 = "0" if p > 0.8 else "1" if p > 0.6 else "2"
    f = fev1 / 4.56
    g2 = "0" if f > 0.8 else "1" if f > 0.5 else "2" if f > 0.3 else "3"
    if _ratio(fev1, fvc) > 0.7:
        g3 = "0"
    elif f > 0.8:
        g3 = "1"
    else:
        g3 = "2" if f > 0.5 else "3" if f > 0.3 else "4"
    return g1, g2, g3


def build_ack(report_fields: list[str]) -> str:
    """The acknowledgement of one reading: its first five fields echoed back."""
    if tag(report_fields) != REPORT or len(report_fields) < 15:
        raise ProtocolError("cannot acknowledge something that is not a full reading")
    pef, fev1 = _float(report_fields[13]), _float(report_fields[14])
    fvc = _float(report_fields[15]) if len(report_fields) > 15 else None
    if pef is None or fev1 is None:
        raise ProtocolError("cannot grade a reading without numbers")
    g1, g2, g3 = grades(pef, fev1, fvc if fvc is not None else 0.0)
    return ",".join(report_fields[:5]) + f",11,1,{g1},{g2},{g3},0,{TERMINATOR}"


def writes(text: str) -> list[bytes]:
    """Cut a frame into GATT writes: one field (with its comma) per write,
    a field longer than 20 bytes in two halves."""
    fields = split(text)
    out: list[bytes] = []
    for i, field in enumerate(fields):
        piece = (field + ",") if i != len(fields) - 1 else field
        data = piece.encode("latin-1")
        if len(data) <= MAX_WRITE:
            out.append(data)
            continue
        half = len(data) // 2
        for part in (data[:half], data[half:]):
            out.extend(part[j:j + MAX_WRITE] for j in range(0, len(part), MAX_WRITE))
    return [d for d in out if d]
