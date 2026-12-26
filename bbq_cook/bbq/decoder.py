"""Pure decoding of raw probe values into degrees Celsius.

Sources (Home Assistant entities, MQTT topics) deliver probe temperatures in a
handful of shapes. The Inkbird IBBQ-4T paired through LocalTuya is the awkward
one: depending on how the DPs are configured it shows up as

* ``f_x100``   - an integer in hundredths of a degree Fahrenheit (7712 -> 77.12 F),
* ``dp107``    - DP 107, a base64 string holding all four probes, 4 bytes per probe,
                 little-endian signed int32, value / 100 = deg F. A raw value of
                 -10 (-0.1 F) means "probe unplugged",
* or an already-converted ``celsius`` / ``fahrenheit`` / ``c_x10`` sensor.

Everything here is side-effect free. Missing / unplugged / garbage values are
returned as ``None`` with a non-ok quality, never as 0.
"""
from __future__ import annotations

import base64
import binascii
import math
import struct
from typing import Any, Optional

from .models import MAX_VALID_C, MIN_VALID_C, Q_INVALID, Q_OK, Q_UNAVAILABLE, Q_UNPLUGGED, f_to_c

__all__ = [
    "KINDS", "KIND_CHOICES", "UNAVAILABLE_STRINGS", "DP107_UNPLUGGED_RAW",
    "decode_dp107_raw", "decode_dp107", "convert_value", "is_unavailable",
]

#: Supported value kinds, in the order shown in a settings UI.
KINDS: tuple[str, ...] = ("celsius", "fahrenheit", "f_x100", "c_x10", "dp107")

#: ``[{"value": kind, "label": human text}, ...]`` for a settings drop-down.
KIND_CHOICES: list[dict[str, str]] = [
    {"value": "celsius", "label": "°C (already converted)"},
    {"value": "fahrenheit", "label": "°F"},
    {"value": "f_x100", "label": "°F × 0.01 integer (LocalTuya raw, e.g. 7712 = 77.12 °F)"},
    {"value": "c_x10", "label": "°C × 0.1 integer (e.g. 254 = 25.4 °C)"},
    {"value": "dp107", "label": "Inkbird DP 107 base64 (all 4 probes, pick probe index 0-3)"},
]

#: Raw strings meaning "the source has no value right now" (compared case-insensitively).
UNAVAILABLE_STRINGS = frozenset({"", "unavailable", "unknown", "none", "null", "offline", "nan"})

#: DP 107 / f_x100 raw value the Inkbird uses for an unplugged probe (-0.1 F).
DP107_UNPLUGGED_RAW = -10

# Plausible range of a DP 107 probe value in deg F; anything outside is garbage.
_DP107_MIN_F = -40.0
_DP107_MAX_F = 900.0

Quality = str


def is_unavailable(raw: Any) -> bool:
    """True for None and the strings HA / MQTT use for "no value"."""
    if raw is None:
        return True
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return False
    return isinstance(raw, str) and raw.strip().lower() in UNAVAILABLE_STRINGS


def decode_dp107_raw(b64: str) -> list[int]:
    """Decode a DP 107 base64 string into raw signed int32 values (deg F x 100).

    Raises ValueError for anything that is not valid base64 of a non-empty
    multiple of 4 bytes.
    """
    if isinstance(b64, (bytes, bytearray)):
        b64 = b64.decode("ascii", errors="replace")
    if not isinstance(b64, str):
        raise ValueError(f"DP 107 value must be a base64 string, got {type(b64).__name__}")
    text = b64.strip()
    try:
        data = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"DP 107 value is not valid base64: {exc}") from None
    if not data or len(data) % 4:
        raise ValueError(f"DP 107 payload must be a non-empty multiple of 4 bytes, got {len(data)}")
    return list(struct.unpack(f"<{len(data) // 4}i", data))


def _dp107_quality(raw: int) -> tuple[Optional[float], Quality]:
    """Classify one raw DP 107 value -> (deg F, quality)."""
    if raw == DP107_UNPLUGGED_RAW:
        return None, Q_UNPLUGGED
    f = raw / 100.0
    if not (_DP107_MIN_F <= f <= _DP107_MAX_F):
        return None, Q_INVALID
    return f, Q_OK


def decode_dp107(b64: str) -> list[Optional[float]]:
    """Decode DP 107 into a list of per-probe deg C (None = unplugged / garbage).

    >>> decode_dp107(base64.b64encode(struct.pack('<4i', 7712, -10, 0, 0)).decode())[1] is None
    True
    """
    out: list[Optional[float]] = []
    for raw in decode_dp107_raw(b64):
        f, _ = _dp107_quality(raw)
        out.append(f_to_c(f))
    return out


def _to_number(raw: Any) -> Optional[float]:
    """Parse ints, floats and numeric strings; None if not a finite number."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
    elif isinstance(raw, (str, bytes, bytearray)):
        try:
            val = float(raw.strip())
        except (ValueError, UnicodeDecodeError):
            return None
    else:
        return None
    return val if math.isfinite(val) else None


def _finish(temp_c: Optional[float]) -> tuple[Optional[float], Quality]:
    if temp_c is None or not math.isfinite(temp_c) or not (MIN_VALID_C <= temp_c <= MAX_VALID_C):
        return None, Q_INVALID
    return temp_c, Q_OK


def convert_value(raw: Any, kind: str, scale: float = 1.0, offset: float = 0.0,
                  index: int = 0) -> tuple[Optional[float], Quality]:
    """Convert one raw source value to ``(deg C or None, quality)``.

    ``scale`` and ``offset`` are a user correction applied to the *raw* number
    (``raw * scale + offset``, in the source's own raw units) before the kind's
    unit conversion; for ``dp107`` they apply to the selected probe's raw int.
    Sentinels (unplugged) are checked on the uncorrected raw value.

    Raises ValueError only for an unknown ``kind`` (a configuration error).
    """
    if kind not in KINDS:
        raise ValueError(f"unknown value kind {kind!r}; expected one of {', '.join(KINDS)}")
    if is_unavailable(raw):
        return None, Q_UNAVAILABLE

    if kind == "dp107":
        try:
            values = decode_dp107_raw(raw)
        except ValueError:
            return None, Q_INVALID
        if not (0 <= index < len(values)):
            return None, Q_INVALID
        rawv = values[index]
        if rawv == DP107_UNPLUGGED_RAW:
            return None, Q_UNPLUGGED
        f, q = _dp107_quality(rawv * scale + offset)
        if q != Q_OK:
            return None, Q_INVALID
        return _finish(f_to_c(f))

    num = _to_number(raw)
    if num is None:
        return None, Q_INVALID
    if kind == "f_x100" and num == DP107_UNPLUGGED_RAW:
        return None, Q_UNPLUGGED
    if kind == "fahrenheit" and num == DP107_UNPLUGGED_RAW / 100.0:
        return None, Q_UNPLUGGED
    val = num * scale + offset
    if kind == "celsius":
        temp_c = val
    elif kind == "fahrenheit":
        temp_c = f_to_c(val)
    elif kind == "f_x100":
        temp_c = f_to_c(val / 100.0)
    else:  # c_x10
        temp_c = val / 10.0
    return _finish(temp_c)
