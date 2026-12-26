"""Table-driven tests for every vent-coach rule."""
import pytest

from bbq.coach import (Advice, CoachConfig, CoachInput, CoachState, decide, diagnose, note_pit,
                       note_vent_change, opening, plan_move, starting_vents, top_share)

NOW = 100_000.0


def inp(**kw):
    base = dict(now=NOW, phase="cook", target=125.0, tolerance=8.0, pit=125.0, pit_age_s=10.0,
                rate5=0.0, rate10=0.0, rate15=0.0, bottom_mm=15.0, top_pct=30.0, last_move_ts=NOW - 3600,
                lid_state="closed", start_bottom_mm=15.0, start_top_pct=30.0)
    base.update(kw)
    return CoachInput(**base)


# (case id, input overrides, coach state overrides, expected rule, expected action, extra checks)
CASES = [
    ("prep does nothing", dict(phase="prep", pit=None), {}, "R0.prep", "none", None),
    ("rest shuts down", dict(phase="rest"), {}, "R0.shutdown", "shutdown",
     lambda a: a.to_bottom == 0 and a.to_top == 0),
    ("rest already shut", dict(phase="rest", bottom_mm=0, top_pct=0), {}, "R0.idle", "none", None),
    ("no pit reading", dict(pit=None), {}, "R1.no_pit", "check", lambda a: "probe" in a.message.lower()),
    ("stale pit reading", dict(pit_age_s=600), {}, "R1.no_pit", "check", None),
    ("lighting: open everything", dict(phase="light", pit=30, bottom_mm=20, top_pct=30), {}, "R2.light_open",
     "set_vent", lambda a: a.vent == "both" and a.to_bottom == 100 and a.to_top == 100),
    ("lighting: wait", dict(phase="light", pit=40, bottom_mm=100, top_pct=100), {}, "R2.light_wait", "none", None),
    ("sear: open everything", dict(phase="sear", pit=150, bottom_mm=10, top_pct=30), {}, "R2.sear_open", "set_vent", None),
    ("lid open: hands off", dict(pit=70, rate5=-20, rate10=-8, lid_state="open"), {}, "R3.lid_open", "none", None),
    ("lid recovering: hands off", dict(pit=110, rate5=5, rate10=3, lid_state="recovering"), {}, "R3.lid_recover", "none", None),
    ("runaway: far over target", dict(pit=150, rate10=0.5, bottom_mm=20), {}, "R4.runaway_bottom", "set_vent",
     lambda a: a.severity == "urgent" and a.to_value == 8 and a.direction == "close"),
    ("runaway: over and climbing fast", dict(pit=133, rate5=2.5, rate10=2.0, rate15=1.8, bottom_mm=15), {},
     "R4.runaway_bottom", "set_vent", None),
    ("runaway with bottom shut -> top", dict(pit=150, bottom_mm=2, top_pct=40), {}, "R4.runaway_top", "set_vent",
     lambda a: a.to_value == 20),
    ("runaway with everything shut -> leak", dict(pit=150, bottom_mm=2, top_pct=5), {}, "R4.runaway_closed", "check",
     lambda a: "leak" in a.message),
    ("approach: close top first", dict(phase="stabilise", pit=75, rate5=6, rate10=5, rate15=4, bottom_mm=100,
                                        top_pct=100), {}, "R5.approach_top", "set_vent",
     lambda a: a.vent == "top" and a.to_value == 30),
    ("approach: then bottom ~20 below", dict(phase="stabilise", pit=100, rate5=5, rate10=5, rate15=4,
                                             bottom_mm=100, top_pct=30, last_move_ts=NOW - 60), {},
     "R5.approach_bottom", "set_vent", lambda a: a.vent == "bottom" and a.to_value == 15),
    ("approach: too early, wait", dict(phase="stabilise", pit=40, rate5=1, rate10=1, rate15=1, bottom_mm=100,
                                       top_pct=100), {}, "R5.approach_wait", "none", None),
    ("settling after a move", dict(pit=118, rate10=0.0, last_move_ts=NOW - 5 * 60), {}, "R6.settling", "wait",
     lambda a: "5 min ago" in a.message),
    ("on target: leave it", dict(pit=126, rate5=0.05, rate10=0.02, rate15=0.0), {}, "R9.leave", "none",
     lambda a: a.message.startswith("Leave it alone")),
    ("slightly high but falling: leave it", dict(pit=133, rate5=-0.4, rate10=-0.3, rate15=-0.3), {}, "R9.leave",
     "none", None),
    ("low but recovering: leave it", dict(pit=117, rate5=0.6, rate10=0.6, rate15=0.6), {}, "R9.leave", "none", None),
    ("heading hot: close top a notch", dict(pit=128, rate5=0.5, rate10=0.5, rate15=0.45), {}, "R6.close_top",
     "set_vent", lambda a: a.vent == "top" and 10 <= a.to_value < 30 and a.direction == "close"),
    ("rising but still well below: don't close (act early only near target)",
     dict(pit=105, rate5=2.0, rate10=1.8, rate15=1.5), {}, "R9.leave", "none", None),
    ("dip-and-recover bounce: cautious rate wins", dict(pit=126, rate5=1.5, rate10=0.8, rate15=0.1), {}, "R9.leave",
     "none", None),
    ("hot with top nearly shut -> bottom", dict(pit=131, rate5=0.3, rate10=0.3, rate15=0.3, top_pct=10,
                                                bottom_mm=15), {}, "R6.close_bottom", "set_vent",
     lambda a: 9 <= a.to_value < 15),
    ("cold: open top a notch", dict(pit=116, rate5=-0.05, rate10=0.0, rate15=0.0), {}, "R6.open_top", "set_vent",
     lambda a: a.vent == "top" and a.to_value in (35.0, 40.0)),
    ("cold with top wide -> bottom", dict(pit=116, rate10=0.0, top_pct=60, bottom_mm=10), {}, "R6.open_bottom",
     "set_vent", lambda a: 10 < a.to_value <= 15),
    ("everything shut and still hot: leave", dict(pit=132, rate5=0.2, rate10=0.2, rate15=0.2, top_pct=10,
                                                  bottom_mm=2), {}, "R6.closed_enough", "none", None),
    ("struggling: poke ash", dict(pit=110, rate10=-0.05, bottom_mm=30, top_pct=50),
     dict(open_moves_while_low=3), "R7.ash", "check", None),
    ("struggling and low fuel: add lump", dict(pit=110, rate10=-0.05, bottom_mm=30, top_pct=50, fuel_kg_left=0.3),
     dict(open_moves_while_low=1), "R7.add_fuel", "add_fuel", None),
    ("struggling after poking ash: add lump", dict(pit=110, rate10=-0.05, bottom_mm=30, top_pct=50,
                                                   ash_poked_ts=NOW - 20 * 60), dict(open_moves_while_low=3),
     "R7.add_fuel", "add_fuel", None),
    ("low but vents below normal: not 'struggling', just open", dict(pit=110, rate10=0.0, bottom_mm=8, top_pct=20),
     dict(open_moves_while_low=4), "R6.open_top", "set_vent", None),
    ("fuel will run out: early warning", dict(pit=125, fuel_kg_left=0.4, fuel_hours_left=1.5, hours_needed=4.0), {},
     "R7.fuel_warn", "add_fuel", None),
    ("just refuelled with vents wide: back to normal", dict(pit=112, bottom_mm=40, top_pct=50,
                                                            fuel_added_ts=NOW - 60, last_move_ts=NOW - 120), {},
     "R7.after_fuel", "set_vent", lambda a: a.vent == "bottom" and a.to_value == 15),
    ("flame-out risk: open bottom", dict(pit=100, rate5=-0.8, rate10=-0.7, rate15=-0.6, bottom_mm=10), {},
     "R8.flameout", "set_vent", lambda a: a.to_value == 20),
]


@pytest.mark.parametrize("name,over,stover,rule,action,check", CASES, ids=[c[0] for c in CASES])
def test_rules(name, over, stover, rule, action, check):
    st = CoachState(**stover)
    a = decide(inp(**over), st)
    assert a.rule == rule, (a.rule, a.message, a.reason)
    assert a.action == action
    assert a.message and isinstance(a.reason, str)
    if check:
        assert check(a), a.to_dict()


def test_decide_is_pure():
    st = CoachState(open_moves_while_low=2)
    before = st.to_dict()
    for c in CASES:
        decide(inp(**c[1]), st)
    assert st.to_dict() == before


def test_never_two_vents_at_once_outside_lighting_and_shutdown():
    """'Never advise two changes at once': only lighting/sear/shutdown may move both vents."""
    for c in CASES:
        a = decide(inp(**c[1]), CoachState(**c[2]))
        if a.vent == "both":
            assert a.rule in ("R2.light_open", "R2.sear_open", "R0.shutdown")


def test_moves_are_small():
    """Fine-control moves stay small: top in 5-10 % notches, bottom at most +50 % / -40 %."""
    for pit in range(100, 150, 2):
        for rate in (-0.6, -0.2, 0.0, 0.2, 0.6):
            for b, t in ((5, 20), (15, 30), (25, 45), (40, 60)):
                a = decide(inp(pit=pit, rate5=rate, rate10=rate, rate15=rate, bottom_mm=b, top_pct=t), CoachState())
                if a.rule.startswith("R6.") and a.action == "set_vent":
                    if a.vent == "top":
                        assert 0 < abs(a.to_value - t) <= 15, (pit, rate, b, t, a.to_dict())
                    else:
                        assert a.to_value <= max(b + 3, b * 1.5) and a.to_value >= b * 0.6 - 1, a.to_dict()


def test_open_never_advised_while_rising_fast():
    for pit in range(100, 125):
        a = decide(inp(pit=pit, rate5=0.5, rate10=0.5, rate15=0.5), CoachState())
        assert a.direction != "open", a.to_dict()


def test_starting_vents_seed_and_learned():
    b, t, why = starting_vents(125, [])
    assert 10 <= b <= 20 and t == 30 and "typical" in why
    b, t, why = starting_vents(125, [{"bottom_mm": 18, "top_pct": 25, "steady_c": 124, "label": "last time"}])
    assert (b, t) == (18, 25) and "Last time 18 mm bottom and 25% top held 124" in why
    b2, t2, _ = starting_vents(160, [{"bottom_mm": 18, "top_pct": 25, "steady_c": 124}])
    assert opening(b2, t2) > opening(18, 25)            # hotter target -> more air
    b3, t3, _ = starting_vents(250, [])
    assert t3 == 100 and b3 >= 40


def test_plan_move_prefers_top_when_top_restricts():
    i = inp(bottom_mm=20, top_pct=20)
    assert top_share(20, 20) > 0.5
    vent, to, _ = plan_move(i, 135, 125, CoachConfig(), "close")
    assert vent == "top" and to < 20
    i = inp(bottom_mm=8, top_pct=60)
    vent, to, _ = plan_move(i, 112, 125, CoachConfig(), "open")
    assert vent == "bottom" and to > 8


def test_diagnose_flags():
    d = diagnose(inp(pit=150), CoachState())
    assert d["runaway"]
    d = diagnose(inp(pit=150, lid_state="open"), CoachState())
    assert not d["runaway"]
    d = diagnose(inp(pit=100, rate5=-0.8, rate10=-0.7, rate15=-0.6), CoachState())
    assert d["flameout"]


def test_note_vent_change_and_pit_counters():
    st = CoachState()
    note_vent_change(st, 110, 125, 15, 30, 18, 30, 15, 30, "cook")
    assert st.open_moves_while_low == 1
    note_vent_change(st, 110, 125, 18, 30, 16, 30, 15, 30, "cook")     # a close doesn't count
    assert st.open_moves_while_low == 1
    note_pit(st, 122, 125)
    assert st.open_moves_while_low == 0
    st2 = CoachState()
    note_vent_change(st2, 110, 125, 100, 30, 15, 30, 15, 30, "stabilise")
    assert st2.approach_done


def test_messages_are_explained():
    for c in CASES:
        a = decide(inp(**c[1]), CoachState(**c[2]))
        if a.action in ("set_vent", "add_fuel", "check"):
            assert len(a.reason) > 20, a.rule
