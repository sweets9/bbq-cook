"""Table-driven tests for bbq.decoder (DP 107, F x 0.01, units, sentinels)."""
from __future__ import annotations

import base64
import struct

import pytest

from bbq.decoder import KIND_CHOICES, KINDS, convert_value, decode_dp107, decode_dp107_raw
from bbq.models import Q_INVALID, Q_OK, Q_UNAVAILABLE, Q_UNPLUGGED, f_to_c


def dp107(*raw: int) -> str:
    return base64.b64encode(struct.pack(f"<{len(raw)}i", *raw)).decode()


FOUR = dp107(7712, -10, 22500, 99999999)   # 77.12 F, unplugged, 225.00 F, garbage


# --------------------------------------------------------------------------- decode_dp107


def test_dp107_all_four_probes():
    out = decode_dp107(FOUR)
    assert len(out) == 4
    assert out[0] == pytest.approx(25.0667, abs=1e-3)      # 77.12 F
    assert out[1] is None                                   # -0.1 F sentinel = unplugged
    assert out[2] == pytest.approx(107.2222, abs=1e-3)     # 225.00 F
    assert out[3] is None                                   # absurd value -> None, never a number


def test_dp107_raw_values_little_endian_signed():
    assert decode_dp107_raw(FOUR) == [7712, -10, 22500, 99999999]
    # explicit little-endian bytes for 7712 = 0x1E20
    assert decode_dp107_raw(base64.b64encode(b"\x20\x1e\x00\x00").decode()) == [7712]


@pytest.mark.parametrize("raw_f100, expected", [
    (-4000, f_to_c(-40.0)),     # lower bound kept
    (90000, f_to_c(900.0)),     # upper bound kept
    (-4001, None), (90001, None), (-2**31, None), (2**31 - 1, None),
    (0, f_to_c(0.0)),           # 0 F is a real (cold) value, not unplugged
])
def test_dp107_range(raw_f100, expected):
    got = decode_dp107(dp107(raw_f100, 7712, 7712, 7712))[0]
    assert got == (None if expected is None else pytest.approx(expected))


@pytest.mark.parametrize("bad", [
    "not base64!!", "QUJD", "", "AAAAAAA=", 12345,
    base64.b64encode(b"\x00" * 15).decode(),   # 15 bytes: not a multiple of 4
])
def test_dp107_bad_input_raises(bad):
    with pytest.raises(ValueError):
        decode_dp107(bad)


# --------------------------------------------------------------------------- convert_value

C77 = f_to_c(77.12)

CASES = [
    # raw, kind, kwargs, expected_c, quality
    (FOUR, "dp107", {"index": 0}, C77, Q_OK),
    (FOUR, "dp107", {"index": 1}, None, Q_UNPLUGGED),
    (FOUR, "dp107", {"index": 2}, f_to_c(225.0), Q_OK),
    (FOUR, "dp107", {"index": 3}, None, Q_INVALID),
    (FOUR, "dp107", {"index": 4}, None, Q_INVALID),
    ("garbage!", "dp107", {}, None, Q_INVALID),
    (FOUR, "dp107", {"index": 0, "offset": 100}, f_to_c(78.12), Q_OK),     # offset in raw units
    ("7712", "f_x100", {}, C77, Q_OK),
    (7712, "f_x100", {}, C77, Q_OK),
    ("-10", "f_x100", {}, None, Q_UNPLUGGED),
    (-10, "f_x100", {}, None, Q_UNPLUGGED),
    ("-0.1", "fahrenheit", {}, None, Q_UNPLUGGED),
    ("77.12", "fahrenheit", {}, C77, Q_OK),
    (212, "fahrenheit", {}, 100.0, Q_OK),
    ("254", "c_x10", {}, 25.4, Q_OK),
    (1072, "c_x10", {}, 107.2, Q_OK),
    ("107.5", "celsius", {}, 107.5, Q_OK),
    (" 21 ", "celsius", {}, 21.0, Q_OK),
    (0, "celsius", {}, 0.0, Q_OK),                       # a real 0 C stays 0 C
    ("100", "celsius", {"scale": 1.02, "offset": -1.0}, 101.0, Q_OK),
    ("1000", "celsius", {"scale": 0.1}, 100.0, Q_OK),
    ("7712", "f_x100", {"scale": 1.0, "offset": 88}, f_to_c(78.0), Q_OK),
    # no value
    (None, "celsius", {}, None, Q_UNAVAILABLE),
    ("unavailable", "celsius", {}, None, Q_UNAVAILABLE),
    ("unknown", "f_x100", {}, None, Q_UNAVAILABLE),
    ("Unavailable", "dp107", {}, None, Q_UNAVAILABLE),
    ("", "fahrenheit", {}, None, Q_UNAVAILABLE),
    ("  ", "celsius", {}, None, Q_UNAVAILABLE),
    ("offline", "celsius", {}, None, Q_UNAVAILABLE),
    # garbage / out of range
    ("abc", "celsius", {}, None, Q_INVALID),
    ("12,5", "celsius", {}, None, Q_INVALID),
    ("inf", "celsius", {}, None, Q_INVALID),
    (True, "celsius", {}, None, Q_INVALID),
    ([1, 2], "celsius", {}, None, Q_INVALID),
    ({"t": 1}, "celsius", {}, None, Q_INVALID),
    ("9999", "celsius", {}, None, Q_INVALID),
    ("-100", "celsius", {}, None, Q_INVALID),
    ("99999999", "f_x100", {}, None, Q_INVALID),
]


@pytest.mark.parametrize("raw, kind, kwargs, expected, quality", CASES)
def test_convert_value(raw, kind, kwargs, expected, quality):
    temp, q = convert_value(raw, kind, **kwargs)
    assert q == quality
    if expected is None:
        assert temp is None
    else:
        assert temp == pytest.approx(expected, abs=1e-6)


def test_dp107_known_value_rounds_to_25_07():
    temp, q = convert_value(dp107(7712, 7712, 7712, 7712), "dp107", index=3)
    assert q == Q_OK and round(temp, 2) == 25.07


def test_unknown_kind_is_config_error():
    with pytest.raises(ValueError):
        convert_value("1", "kelvin")


def test_kind_choices_cover_all_kinds():
    assert [c["value"] for c in KIND_CHOICES] == list(KINDS)
    assert all(c["label"] for c in KIND_CHOICES)
