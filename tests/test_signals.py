"""Smoothing, rate of change, lid-open and stall detection."""
import math
import random

import pytest

from bbq.signals import LidDetector, Series, Smoother, StallDetector, slope_lsq


def test_slope_lsq_exact_line():
    pts = [(t, 100 + 0.05 * t) for t in range(0, 600, 15)]
    assert slope_lsq(pts) == pytest.approx(0.05)


def test_slope_needs_two_points():
    assert slope_lsq([(0, 1)]) is None
    assert slope_lsq([(5, 1), (5, 2)]) is None


def test_smoother_rejects_single_spike():
    s = Smoother(tau_s=30)
    for t in range(0, 300, 15):
        s.update(t, 120.0)
    v = s.update(300, 250.0)  # one radio glitch
    assert v == pytest.approx(120.0, abs=0.5)


def test_smoother_tracks_step_with_time_constant():
    s = Smoother(tau_s=60)
    s.update(0, 100.0)
    s.update(15, 100.0)
    for t in range(30, 30 + 600, 15):
        v = s.update(t, 130.0)
    assert v == pytest.approx(130.0, abs=0.5)


def test_smoother_ignores_none_and_resets_after_gap():
    s = Smoother(tau_s=60, reset_after_s=180)
    s.update(0, 100.0)
    assert s.update(15, None) == 100.0
    # after a long gap a fresh value is taken as-is, not blended with stale data
    assert s.update(1000, 140.0) == 140.0


@pytest.mark.parametrize("rate_per_min,window", [(1.0, 300), (-0.5, 600), (0.0, 900), (3.0, 300)])
def test_series_rate_per_min(rate_per_min, window):
    ser = Series()
    rng = random.Random(1)
    for t in range(0, 1800, 15):
        ser.add(t, 120 + rate_per_min * t / 60 + rng.gauss(0, 0.05))
    r = ser.rate_per_min(1785, window)
    assert r == pytest.approx(rate_per_min, abs=0.05)


def test_series_rate_none_when_window_not_covered():
    ser = Series()
    for t in range(0, 120, 15):
        ser.add(t, 100 + t)
    assert ser.rate_per_min(105, 600) is None          # only 2 min of a 10 min window


def test_series_rate_none_when_data_stale():
    ser = Series()
    for t in range(0, 900, 15):
        ser.add(t, 100)
    assert ser.rate_per_min(900 + 600, 900) is None    # last point 10 min old


def test_series_rate_since_trims_window():
    ser = Series()
    for t in range(0, 900, 15):
        ser.add(t, 100 if t < 600 else 100 + (t - 600) * 0.1)   # flat then rising 6/min
    full = ser.rate_per_min(885, 900)
    trimmed = ser.rate_per_min(885, 900, since=600)
    assert trimmed == pytest.approx(6.0, abs=0.1)
    assert full < trimmed
    assert ser.rate_per_min(885, 900, since=800) is None  # less than 4 min left


def _feed_lid(det, seq, t0=0, dt=15):
    states = []
    for i, v in enumerate(seq):
        states.append(det.update(t0 + i * dt, v))
    return states


def test_lid_open_detected_and_recovers():
    det = LidDetector()
    steady = [125.0] * 40
    drop = [110.0, 85.0, 70.0, 65.0]
    recovery = [80.0, 95.0, 105.0, 112.0, 118.0, 121.0] + [124.0] * 40
    states = _feed_lid(det, steady + drop + recovery)
    assert "open" in states
    assert "recovering" in states
    assert states[-1] == "closed"
    assert det.ended_ts is not None
    # never reported closed while still dropping
    i_open = states.index("open")
    assert all(s != "closed" for s in states[i_open:i_open + 8])


def test_lid_not_triggered_by_slow_drift():
    det = LidDetector()
    seq = [125.0 - 0.1 * i for i in range(200)]           # -0.4 C/min: a fire slowly fading
    assert set(_feed_lid(det, seq)) == {"closed"}


def test_lid_not_triggered_by_noise():
    det = LidDetector()
    rng = random.Random(3)
    seq = [125 + rng.gauss(0, 0.6) for _ in range(500)]
    assert set(_feed_lid(det, seq)) == {"closed"}


def test_lid_recovery_to_new_lower_level_ends():
    """Cold meat on: the pit settles 10 C lower; the detector must not stay 'recovering' for 25 min."""
    det = LidDetector()
    seq = [125.0] * 40 + [100, 70, 60] + [80, 95, 105, 110, 112, 113] + [113.0] * 60
    states = _feed_lid(det, seq)
    end = len(states) - 1 - states[::-1].index("recovering")
    assert (end - 43) * 15 <= 15 * 60       # finished within ~15 min of the lid closing
    assert states[-1] == "closed"


def _stall_run(profile_seq, det):
    ser = Series()
    states = []
    for t, v in profile_seq:
        ser.add(t, v)
        states.append((t, det.update(t, v, ser)))
    return states


def test_stall_detected_and_ends():
    det = StallDetector(zone_lo=62, zone_hi=80)
    seq = []
    t = 0
    v = 40.0
    while v < 66:                       # rising 10 C/h
        seq.append((t, v)); t += 60; v += 10 / 60
    for _ in range(3 * 60):             # 3 h stall at +1 C/h
        seq.append((t, v)); t += 60; v += 1 / 60
    for _ in range(90):                 # breaks out at 12 C/h
        seq.append((t, v)); t += 60; v += 12 / 60
    states = _stall_run(seq, det)
    names = [s for _, s in states]
    assert "stalled" in names and names[-1] == "done"
    started = det.started_ts
    assert 60 * 60 * 2.0 < started < 60 * 60 * 3.5   # began shortly after reaching 66 C
    assert det.ended_ts > started + 2.5 * 3600


def test_no_stall_when_rising_steadily():
    det = StallDetector(zone_lo=62, zone_hi=80)
    seq = [(t * 60, 40 + t * 10 / 60) for t in range(0, 360)]
    assert "stalled" not in [s for _, s in _stall_run(seq, det)]


def test_no_stall_outside_zone():
    det = StallDetector(zone_lo=62, zone_hi=80)
    seq = [(t * 60, 45.0) for t in range(0, 240)]      # flat at 45: not a stall, meat just went on
    assert "stalled" not in [s for _, s in _stall_run(seq, det)]
