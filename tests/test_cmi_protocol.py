"""SpiroLink protocol tests. What we send is pinned exactly; the frames in the checksum test have the form a real meter sends."""

from __future__ import annotations

import importlib.util
import pathlib
import sys
from datetime import datetime

import pytest

_spec = importlib.util.spec_from_file_location(
    "peakflow_cmi_protocol",
    pathlib.Path(__file__).parents[1] / "custom_components" / "peakflow" / "meters" / "cmi_protocol.py",
)
P = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = P
_spec.loader.exec_module(P)

HEAD = "#db_sk_report_info_b1,0b1,A123456789,B8.01,9"


def report(pef="587", fev1="5.11", fvc="6.20", mid=None, tail=",4.1,3.2,1.5,0,\r\n") -> str:
    mid = mid or ["s5", "6", "7", "8", "9", "10", "11", "12"]
    return ",".join([HEAD, *mid, pef, fev1, fvc]) + tail


@pytest.mark.parametrize(
    ("name", "ok"),
    [("A123456789", True), ("z000000000", True), ("HCF-A0B1C2D3E4F5", False), ("A12345678", False),
     ("AB23456789", False), ("A1234567890", False), ("", False), (None, False)],
)
def test_name_pattern(name, ok):
    assert P.is_meter_name(name) is ok


def test_split():
    assert P.split("a,b,,\r\n") == ["a", "b", "", "\r\n"]
    assert P.split("a,b,,") == ["a", "b"]  # trailing empty fields dropped
    assert P.split("") == []


def test_hello_reply_matches_the_app():
    hello = P.split("#db_sk_b1_ip,0b1,A123456789,B8.01,x,y,\r\n")
    reply = P.build_hello_reply(hello, datetime(2026, 12, 1, 9, 5, 7))
    # all but the last two fields, then the fixed tail with the default predictions
    assert reply == (
        "#db_sk_b1_ip,0b1,A123456789,B8.01,x,"
        "19,1,428,3.23,3.82,0.0,0.02,0.09,1,-4.0,170.0,78,0,2026-12-01 09:05:07,0,\r\n"
    )
    assert ",19,1,610,3.23," in P.build_hello_reply(hello, datetime(2026, 1, 1), pef=610)
    with pytest.raises(P.ProtocolError):
        P.build_hello_reply(P.split(report()), datetime(2026, 1, 1))


def test_report_fields():
    r = P.parse_report(P.split(report()))
    assert (r.pef, r.fev1) == (587, 5.11)
    assert r.extra == {"fvc": 6.2, "mef75": 4.1, "mef50": 3.2, "mef25": 1.5}
    assert r.measured_at is None
    assert r.ident == "0b1,A123456789,B8.01,9,s5,6,7,8,9,10,11,12"


def test_report_timestamp_found_where_expected():
    mid = ["1", "2026-12-01 10:57:53", "7", "8", "9", "10", "11", "12"]
    r = P.parse_report(P.split(report(mid=mid)))
    assert r.measured_at == datetime(2026, 12, 1, 10, 57, 53)
    # an impossible date is not a time
    mid[1] = "2026-13-41 10:57:53"
    assert P.parse_report(P.split(report(mid=mid))).measured_at is None


def test_report_without_the_optional_values():
    r = P.parse_report(P.split(report(fvc="", tail="")))
    assert (r.pef, r.fev1, r.extra) == (587, 5.11, {})


@pytest.mark.parametrize(
    "text",
    [report(pef="abc"), report(fev1=""), report(pef="0"), report(pef="1300"), report(fev1="12"),
     report(pef="nan"), "#db_sk_report_info_b1,0b1,A1,B8.01,9,too,short\r\n", "#db_sk_b1_ip,a,b\r\n"],
)
def test_unreadable_reports_are_refused(text):
    with pytest.raises(P.ProtocolError):
        P.parse_report(P.split(text))


@pytest.mark.parametrize(
    ("pef", "fev1", "fvc", "want"),
    [
        (587, 5.11, 6.2, ("0", "0", "0")),   # all above 80 %
        (500, 3.0, 5.0, ("1", "1", "2")),    # 76 %, 66 %, ratio 0.6 with FEV1 in the 50-80 band
        (300, 2.0, 4.0, ("2", "2", "3")),
        (300, 1.0, 4.0, ("2", "3", "4")),
        (600, 4.0, 6.0, ("0", "0", "1")),    # ratio below 0.7 but FEV1 above 80 %
        (600, 4.0, 0.0, ("0", "0", "0")),    # division by zero counts as infinity
    ],
)
def test_grades_follow_the_apps_rules(pef, fev1, fvc, want):
    assert P.grades(pef, fev1, fvc) == want


def test_ack_echoes_the_first_five_fields():
    assert P.build_ack(P.split(report())) == HEAD + ",11,1,0,0,0,0,\r\n"
    with pytest.raises(P.ProtocolError):
        P.build_ack(P.split("#db_sk_b1_ip,a,b,c,d,e\r\n"))


def test_writes_are_one_field_each_and_never_over_20_bytes():
    reply = P.build_hello_reply(P.split("#db_sk_b1_ip,0b1,A123456789,B8.01,x,y,\r\n"), datetime(2026, 12, 1, 9, 5, 7))
    parts = P.writes(reply)
    assert b"".join(parts) == reply.encode()
    assert parts[0] == b"#db_sk_b1_ip," and parts[-1] == b"\r\n"
    assert b"2026-12-01 09:05:07," in parts  # exactly 20 bytes: sent whole
    assert max(len(p) for p in parts) <= 20
    long = "#db_sk_report_info_b1,x\r\n"  # a 22-byte first field goes in two halves
    assert P.writes(long)[:2] == [b"#db_sk_repo", b"rt_info_b1,"]
    assert all(len(p) <= 20 for p in P.writes("#db_sk," + "z" * 95 + ",\r\n"))


def frames(chunks: list[bytes]) -> tuple[list[str], P.Assembler]:
    a = P.Assembler()
    out: list[str] = []
    for c in chunks:
        out += a.feed(c)
    return out, a


def test_assembler_joins_fragments():
    text = report()
    data = text.encode()
    out, a = frames([data[i:i + 20] for i in range(0, len(data), 20)])
    assert out == [text] and not a.pending


def test_assembler_two_frames_in_one_notification_and_noise():
    a_text, b_text = report(pef="500"), report(pef="510")
    out, a = frames([b"junk" + a_text.encode() + b_text.encode()[:30], b_text.encode()[30:]])
    assert out == [a_text, b_text] and not a.pending


def test_assembler_unterminated_frames():
    one = report(tail="")  # no CR LF, as when each notification is a whole frame
    out, a = frames([one.encode()])
    assert out == [] and a.pending
    assert not P.is_complete(one)
    # the next frame's start also ends the one before it
    out, a = frames([one.encode(), report().encode()])
    assert out == [one, report()] and not a.pending


def test_checksum():
    assert P.crc16(b"123456789") == 0x31C3  # the published check value of CRC-16/XMODEM
    body = "#db_sk_report_info_b1,0b1,id,V2.05,1,23,001,001,2026-01-02 08:30:15,1,65532,170,78,452,3.48,4.21,5.92,3.71,1.84,3.42,0,1A2B"
    good = f"{body},{P.crc16(body.encode()):04X}\r\n"
    assert P.is_complete(good)
    r = P.parse_report(P.split(good))
    assert (r.pef, r.fev1, r.extra["fvc"], r.measured_at) == (452, 3.48, 4.21, datetime(2026, 1, 2, 8, 30, 15))
    assert not P.is_complete(good.replace(",452,", ",552,"))  # damaged
    assert not P.is_complete(good.replace("1A2B", ""))  # a piece went missing
    assert not P.is_complete(good[:-2])  # the end has not arrived
    assert not P.is_complete(good[:-12] + good[-4:])  # the comma before the checksum went missing too
    assert not P.is_complete(report())  # a reading has to have a checksum
    assert P.is_complete("#db_sk_b1_ip,0b1,A1,B8.01,x,y,\r\n")  # a hello does not


def test_hello_with_too_few_fields_is_not_answered():
    with pytest.raises(P.ProtocolError):
        P.build_hello_reply(["#db_sk_b1_ip", "\r\n"], datetime(2026, 1, 2))


def test_pef_that_rounds_to_nothing():
    with pytest.raises(P.ProtocolError):
        P.parse_report(P.split(report(pef="0.4")))


def test_assembler_prefix_split_across_notifications_and_garbage():
    out, a = frames([b"xx#db", b"_sk_b1_ip,a\r\n"])
    assert out == ["#db_sk_b1_ip,a\r\n"]
    out, a = frames([b"no frame here at all"])
    assert out == [] and not a.pending
    out, a = frames([b"#db_sk" + b"z" * 9000])
    assert not a.pending  # a frame that never ends is dropped
