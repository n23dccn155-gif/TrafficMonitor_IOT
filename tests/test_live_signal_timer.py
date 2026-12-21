import pytest

from monitor.services.live_signal_timer import LiveSignalTimer, parse_signal_config
from src.traffic_monitor.traffic_rules.schemas import SignalTimeline
from src.traffic_monitor.traffic_rules.signal_controller import build_fsm_schedule

# Exact test case from specification:
# totalCycle = 73s, redA = 31s, redB = 51s
SPEC_CASE = {
    "mode": "timed",
    "green_a": 40,
    "yellow_a": 2,
    "all_red_after_a": 3,
    "green_b": 20,
    "yellow_b": 2,
    "all_red_after_b": 6,
}

FAST_CASE = {
    "mode": "timed",
    "green_a": 5,
    "yellow_a": 2,
    "all_red_after_a": 1,
    "green_b": 4,
    "yellow_b": 1,
    "all_red_after_b": 2,
}


def make_timer(config=SPEC_CASE, now_ms=0):
    timeline = SignalTimeline(timeline_id="t", version=1, video_id="live", mode="live", changes=[])
    return LiveSignalTimer(timeline, parse_signal_config(config), now_ms), timeline


def test_spec_case_exact_six_states_and_countdowns():
    """Verify exact test case: 40/2/3/20/2/6 -> cycle=73s, redA=31s, redB=51s."""
    timer, timeline = make_timer(SPEC_CASE)

    st0 = timer.state(0)
    assert st0["phase"] == "A_GREEN"
    assert st0["derived"] == {
        "total_cycle_sec": 73,
        "red_sec": {"A": 31, "B": 51},
        "red_a": 31,
        "red_b": 51,
    }
    assert st0["roads"]["A"] == {"phase": "GREEN", "remaining_ms": 40000}
    assert st0["roads"]["B"] == {"phase": "RED", "remaining_ms": 45000}

    # Entering A_YELLOW at t=40s
    assert timer.advance(40000) == ["A_YELLOW"]
    st40 = timer.state(40000)
    assert st40["roads"]["A"] == {"phase": "YELLOW", "remaining_ms": 2000}
    assert st40["roads"]["B"] == {"phase": "RED", "remaining_ms": 5000}

    # Critical handoff: A_YELLOW -> ALL_RED_AFTER_A at t=42s
    # Road A starts counting down Red from 31s; Road B shows exactly 3s remaining!
    assert timer.advance(42000) == ["ALL_RED_AFTER_A"]
    st42 = timer.state(42000)
    assert st42["phase"] == "ALL_RED_AFTER_A"
    assert st42["roads"]["A"] == {"phase": "RED", "remaining_ms": 31000}
    assert st42["roads"]["B"] == {"phase": "RED", "remaining_ms": 3000}

    # Halfway through ALL_RED_AFTER_A (t=44.2s): never stuck at 0, never negative
    st44 = timer.state(44200)
    assert st44["roads"]["A"] == {"phase": "RED", "remaining_ms": 28800}
    assert st44["roads"]["B"] == {"phase": "RED", "remaining_ms": 800}

    # Entering B_GREEN at t=45s
    assert timer.advance(45000) == ["B_GREEN"]
    st45 = timer.state(45000)
    assert st45["roads"]["A"] == {"phase": "RED", "remaining_ms": 28000}
    assert st45["roads"]["B"] == {"phase": "GREEN", "remaining_ms": 20000}

    # Entering B_YELLOW at t=65s
    assert timer.advance(65000) == ["B_YELLOW"]
    st65 = timer.state(65000)
    assert st65["roads"]["A"] == {"phase": "RED", "remaining_ms": 8000}
    assert st65["roads"]["B"] == {"phase": "YELLOW", "remaining_ms": 2000}

    # Critical handoff: B_YELLOW -> ALL_RED_AFTER_B at t=67s
    # Road B starts counting down Red from 51s; Road A shows exactly 6s remaining!
    assert timer.advance(67000) == ["ALL_RED_AFTER_B"]
    st67 = timer.state(67000)
    assert st67["phase"] == "ALL_RED_AFTER_B"
    assert st67["roads"]["B"] == {"phase": "RED", "remaining_ms": 51000}
    assert st67["roads"]["A"] == {"phase": "RED", "remaining_ms": 6000}

    # Wrap to new cycle at t=73s
    assert timer.advance(73000) == ["A_GREEN"]
    assert [(c.at_video_ms, c.phase) for c in timeline.changes] == [
        (0, "A_GREEN"),
        (40000, "A_YELLOW"),
        (42000, "ALL_RED_AFTER_A"),
        (45000, "B_GREEN"),
        (65000, "B_YELLOW"),
        (67000, "ALL_RED_AFTER_B"),
        (73000, "A_GREEN"),
    ]


def test_zero_all_red_skips_clearance_state_cleanly():
    cfg = {
        "mode": "timed",
        "green_a": 5,
        "yellow_a": 2,
        "all_red_after_a": 0,
        "green_b": 4,
        "yellow_b": 1,
        "all_red_after_b": 0,
    }
    timer, timeline = make_timer(cfg)
    assert timer.advance(6999) == ["A_YELLOW"]
    st = timer.state(6999)
    assert st["roads"]["A"] == {"phase": "YELLOW", "remaining_ms": 1}
    assert st["roads"]["B"] == {"phase": "RED", "remaining_ms": 1}
    assert timer.advance(7000) == ["B_GREEN"]
    st_after = timer.state(7000)
    assert st_after["phase"] == "B_GREEN"
    assert st_after["roads"]["A"] == {"phase": "RED", "remaining_ms": 5000}
    assert st_after["roads"]["B"] == {"phase": "GREEN", "remaining_ms": 4000}
    assert timer.advance(12000) == ["B_YELLOW", "A_GREEN"]
    assert [(c.at_video_ms, c.phase) for c in timeline.changes] == [
        (0, "A_GREEN"),
        (5000, "A_YELLOW"),
        (7000, "B_GREEN"),
        (11000, "B_YELLOW"),
        (12000, "A_GREEN"),
    ]


def test_extensible_three_phase_array_schedule():
    """FSM works seamlessly for 3+ phases without changing any state-machine logic."""
    phases = [
        {"id": "A", "green": 10, "yellow": 2, "allRedAfter": 2},
        {"id": "B", "green": 8, "yellow": 2, "allRedAfter": 1},
        {"id": "C", "green": 6, "yellow": 2, "allRedAfter": 3},
    ]
    schedule = build_fsm_schedule(phases)
    assert schedule.total_cycle_sec == 36
    assert schedule.red_sec == {"A": 24, "B": 26, "C": 28}

    timer, timeline = make_timer({"mode": "timed", "phases": phases})
    timer.advance(36000)
    assert [c.phase for c in timeline.changes] == [
        "A_GREEN", "A_YELLOW", "ALL_RED_AFTER_A",
        "B_GREEN", "B_YELLOW", "ALL_RED_AFTER_B",
        "C_GREEN", "C_YELLOW", "ALL_RED_AFTER_C",
        "A_GREEN",
    ]
    # Entering ALL_RED_AFTER_B at t=24s: C turns green in 1s, B red=26s, A red=12s
    ev = schedule.evaluate_at(24000)
    assert ev["phase"] == "ALL_RED_AFTER_B"
    assert ev["roads"]["C"]["remaining_ms"] == 1000
    assert ev["roads"]["B"]["remaining_ms"] == 26000
    assert ev["roads"]["A"]["remaining_ms"] == 12000


def test_pending_config_applies_at_start_of_next_cycle():
    timer, timeline = make_timer(FAST_CASE)  # cycle = 15s (5+2+1+4+1+2)
    timer.advance(3000)
    new_cfg = parse_signal_config({
        "mode": "timed",
        "apply_mode": "next_cycle",
        "green_a": 10,
        "yellow_a": 2,
        "all_red_after_a": 2,
        "green_b": 6,
        "yellow_b": 2,
        "all_red_after_b": 3,
    })
    timer.configure(new_cfg, 3000)
    assert timer.has_pending_config is True
    # Still using old cycle during current cycle!
    assert timer.state(3000)["derived"]["total_cycle_sec"] == 15
    assert timer.state(3000)["pending_config"]["derived"]["total_cycle_sec"] == 25

    timer.advance(14999)
    assert timer.has_pending_config is True
    assert timer.phase == "ALL_RED_AFTER_B"

    # Exactly at cycle end (t=15000), pendingConfig takes over smoothly.
    timer.advance(15000)
    assert timer.has_pending_config is False
    assert timer.phase == "A_GREEN"
    assert timer.state(15000)["derived"]["total_cycle_sec"] == 25
    assert timer.state(15000)["roads"]["A"]["remaining_ms"] == 10000
    assert timer.state(15000)["pending_config"] is None


def test_immediate_apply_clamps_and_never_jumps_a_green_to_b_green():
    timer, _ = make_timer(FAST_CASE)  # A_GREEN 5s, A_YELLOW 2s, ALL_RED_AFTER_A 1s
    timer.advance(3000)
    assert timer.phase == "A_GREEN"

    # Shortening green_a to 2s (< elapsed 3s) advances safely to A_YELLOW, never B_GREEN.
    shorter = parse_signal_config({**FAST_CASE, "apply_mode": "immediate", "green_a": 2})
    timer.configure(shorter, 3000)
    assert timer.phase == "A_YELLOW"
    assert timer.state(3000)["roads"]["A"]["remaining_ms"] == 2000

    # Entering ALL_RED_AFTER_A then immediately setting all_red_after_a=0 skips to B_GREEN cleanly.
    timer.advance(5000)
    assert timer.phase == "ALL_RED_AFTER_A"
    no_red = parse_signal_config({**FAST_CASE, "apply_mode": "immediate", "green_a": 2, "all_red_after_a": 0})
    timer.configure(no_red, 5200, protect_hardware=False)
    assert timer.phase == "B_GREEN"
    assert timer.state(5200)["roads"]["B"]["remaining_ms"] == 4000


def test_restart_apply_mode_from_conflicting_green_runs_safe_handoff():
    """Restart while B is green: finish B yellow + configured all-red before A green."""
    timer, timeline = make_timer(FAST_CASE)  # cycle = 15s (5+2+1+4+1+2)
    timer.advance(9000)
    assert timer.phase == "B_GREEN"

    restarted = parse_signal_config({**SPEC_CASE, "apply_mode": "restart"})
    timer.configure(restarted, 9000)
    st = timer.state(9000)
    # SPEC_CASE: yellow_b=2s, all_red_after_b=6s -> handoff 8s before A_GREEN.
    assert st["phase"] == "B_YELLOW"
    assert st["derived"]["total_cycle_sec"] == 73
    assert st["derived"]["red_a"] == 31
    assert st["derived"]["red_b"] == 51
    assert st["roads"]["B"] == {"phase": "YELLOW", "remaining_ms": 2000}
    assert st["roads"]["A"] == {"phase": "RED", "remaining_ms": 8000}
    assert st["pending_config"] is None

    assert timer.advance(10999) == []
    assert timer.advance(11000) == ["ALL_RED_AFTER_B"]
    mid = timer.state(11000)
    assert mid["roads"]["A"] == {"phase": "RED", "remaining_ms": 6000}
    assert mid["roads"]["B"] == {"phase": "RED", "remaining_ms": 51000}

    assert timer.advance(16999) == []
    assert timer.advance(17000) == ["A_GREEN"]
    st17 = timer.state(17000)
    assert st17["phase"] == "A_GREEN"
    assert st17["cycle_elapsed_ms"] == 0
    assert st17["roads"]["A"] == {"phase": "GREEN", "remaining_ms": 40000}
    assert st17["roads"]["B"] == {"phase": "RED", "remaining_ms": 45000}
    assert (17000, "A_GREEN") in [(c.at_video_ms, c.phase) for c in timeline.changes]


def test_restart_from_same_green_starts_cycle_immediately():
    # Same route already green: no extra wait.
    timer, _ = make_timer(FAST_CASE)
    timer.advance(2000)
    assert timer.phase == "A_GREEN"
    timer.configure(parse_signal_config({**SPEC_CASE, "apply_mode": "restart"}), 2000)
    assert timer.phase == "A_GREEN"
    assert timer.state(2000)["cycle_elapsed_ms"] == 0
    assert timer.state(2000)["roads"]["A"]["remaining_ms"] == 40000


@pytest.mark.parametrize(("phase", "now_ms", "boundary_ms", "resume_now"), [
    ("ALL_RED_AFTER_A", 7500, 8000, "B_GREEN"),
    ("ALL_RED_AFTER_B", 13500, 15000, "A_GREEN"),
])
@pytest.mark.parametrize("apply_mode", ["restart", "immediate"])
def test_hardware_apply_keeps_current_clearance(phase, now_ms, boundary_ms, resume_now, apply_mode):
    timer, _ = make_timer(FAST_CASE)
    timer.advance(now_ms)
    assert timer.phase == phase
    new_config = parse_signal_config({
        **SPEC_CASE, "apply_mode": apply_mode, "all_red_after_a": 0, "all_red_after_b": 0,
    })
    timer.configure(new_config, now_ms)
    assert timer.phase == phase
    first_green = "A_GREEN" if apply_mode == "restart" else resume_now
    first_road = first_green[0]
    assert timer.state(now_ms)["roads"][first_road]["remaining_ms"] == boundary_ms - now_ms
    assert timer.advance(boundary_ms - 1) == []
    assert timer.advance(boundary_ms) == [first_green]
    assert timer.state(boundary_ms)["roads"][first_road]["remaining_ms"] == (
        SPEC_CASE[f"green_{first_road.lower()}"] * 1000
    )


def test_safe_handoff_skips_zero_all_red_and_survives_repeated_restart():
    # all_red_after_b = 0 -> only yellow before the new cycle.
    timer, _ = make_timer(FAST_CASE)
    timer.advance(9000)  # B_GREEN
    cfg = parse_signal_config({
        "mode": "timed", "apply_mode": "restart",
        "green_a": 25, "yellow_a": 3, "all_red_after_a": 2,
        "green_b": 29, "yellow_b": 3, "all_red_after_b": 0,
    })
    timer.configure(cfg, 9000)
    assert timer.phase == "B_YELLOW"
    assert timer.state(9000)["roads"]["A"]["remaining_ms"] == 3000
    assert timer.advance(11999) == []
    assert timer.advance(12000) == ["A_GREEN"]

    # Repeated restart during handoff must not shorten the remaining wait.
    timer2, _ = make_timer(FAST_CASE)
    timer2.advance(9000)
    long_cfg = parse_signal_config({**SPEC_CASE, "apply_mode": "restart"})
    timer2.configure(long_cfg, 9000)  # B_YELLOW 9-11s, ALL_RED_AFTER_B 11-17s
    timer2.advance(10000)
    assert timer2.phase == "B_YELLOW"
    timer2.configure(long_cfg, 10000)
    timer2.advance(12000)
    assert timer2.phase == "ALL_RED_AFTER_B"
    assert timer2.advance(16999) == []
    assert timer2.advance(17000) == ["A_GREEN"]


def test_manual_to_timed_handles_conflicting_phase_safely():
    # Manual B_GREEN -> timed restart: yellow B, all-red B, then A green.
    timer, _ = make_timer({"mode": "manual", "phase": "B_GREEN"})
    timer.configure(parse_signal_config({**FAST_CASE, "apply_mode": "restart"}), 1000)
    assert timer.phase == "B_YELLOW"
    assert timer.state(1000)["roads"]["A"]["remaining_ms"] == 3000  # yellow_b=1 + all_red_after_b=2
    timer.advance(4000)
    assert timer.phase == "A_GREEN"
    assert timer.state(4000)["roads"]["A"]["remaining_ms"] == 5000

    # Manual A_GREEN -> timed restart: same route, immediate fresh cycle.
    timer2, _ = make_timer({"mode": "manual", "phase": "A_GREEN"})
    timer2.configure(parse_signal_config({**FAST_CASE, "apply_mode": "restart"}), 1000)
    assert timer2.phase == "A_GREEN"
    assert timer2.state(1000)["roads"]["A"]["remaining_ms"] == 5000

    # Manual both-yellow -> timed: no conflicting green, start immediately.
    timer3, _ = make_timer({"mode": "manual", "phase": "ALL_YELLOW"})
    timer3.configure(parse_signal_config({**FAST_CASE, "apply_mode": "restart"}), 1000)
    assert timer3.phase == "A_GREEN"


def test_late_configure_replays_due_scheduled_changes_first():
    timer, timeline = make_timer(FAST_CASE)  # 5+2+1+4+1+2 = 15s
    timer.configure({"mode": "manual", "phase": "ALL_YELLOW"}, 16300)
    assert [(c.at_video_ms, c.phase) for c in timeline.changes] == [
        (0, "A_GREEN"),
        (5000, "A_YELLOW"),
        (7000, "ALL_RED_AFTER_A"),
        (8000, "B_GREEN"),
        (12000, "B_YELLOW"),
        (13000, "ALL_RED_AFTER_B"),
        (15000, "A_GREEN"),
        (16300, "ALL_YELLOW"),
    ]
    assert timeline.get_phase_at(15000) == "A_GREEN"
    assert timeline.get_phase_at(16300) == "ALL_YELLOW"


def test_manual_phase_holds_and_all_yellow_suspends_enforcement():
    timer, timeline = make_timer({"mode": "manual", "phase": "A_GREEN"})
    timer.configure({"mode": "manual", "phase": "ALL_YELLOW"}, 1000)
    assert timer.paused and timer.state(1500)["paused"] is True
    timer.configure({"mode": "manual", "phase": "B_GREEN"}, 5000)
    assert timer.phase == "B_GREEN" and not timer.paused
    assert timer.advance(60000) == []
    assert timer.state(60000) == {
        "mode": "manual",
        "phase": "B_GREEN",
        "remaining_ms": 0,
        "roads": {
            "A": {"phase": "RED", "remaining_ms": 0},
            "B": {"phase": "GREEN", "remaining_ms": 0},
        },
        "paused": False,
        "warming_up": False,
        "pending_config": None,
    }
    timer.configure(parse_signal_config(FAST_CASE), 61000)
    # B_GREEN -> timed must pass yellow (1s) + all-red after B (2s) before A_GREEN.
    assert timer.phase == "B_YELLOW"
    assert timer.advance(61999) == []
    assert timer.advance(62000) == ["ALL_RED_AFTER_B"]
    assert timer.advance(63999) == []
    assert timer.advance(64000) == ["A_GREEN"]
    assert timer.advance(69000) == ["A_YELLOW"]


@pytest.mark.parametrize("config", [
    None,
    [],
    {"mode": "auto"},
    {"mode": "manual", "phase": "UNKNOWN"},
    {"mode": "manual", "phase": "ALL_RED"},
    {**SPEC_CASE, "green_a": 0},
    {**SPEC_CASE, "green_b": 301},
    {**SPEC_CASE, "yellow_a": 0},
    {**SPEC_CASE, "yellow_b": 31},
    {**SPEC_CASE, "all_red_after_a": -1},
    {**SPEC_CASE, "all_red_after_b": 61},
    {**SPEC_CASE, "green_a": "40"},
    {**SPEC_CASE, "green_b": True},
    {**SPEC_CASE, "all_red_after_a": False},
    {**SPEC_CASE, "all_red_after_b": 1.5},
    {**SPEC_CASE, "red_a": 31},
    {**SPEC_CASE, "red_b": 51},
    {**SPEC_CASE, "a_red": 31},
    {**SPEC_CASE, "b_red": 51},
    {**SPEC_CASE, "apply_mode": "invalid"},
    {k: v for k, v in SPEC_CASE.items() if k != "all_red_after_a"},
    {k: v for k, v in SPEC_CASE.items() if k != "all_red_after_b"},
])
def test_invalid_signal_config_is_rejected(config):
    with pytest.raises(ValueError):
        parse_signal_config(config)


TG_CASES = [
    ("TG1", 25, 3, 2, 29, 3, 2, 64, 36, 32),
    ("TG2", 25, 3, 0, 29, 3, 0, 60, 32, 28),
    ("TG3", 25, 3, 1, 29, 3, 4, 65, 37, 33),
    ("TG4", 25, 3, 0, 29, 3, 2, 62, 34, 30),
    ("TG5", 25, 3, 2, 29, 3, 0, 62, 34, 30),
]


@pytest.mark.parametrize("name,ga,ya,ra,gb,yb,rb,total,red_a,red_b", TG_CASES)
def test_tg_cases_total_red_and_phase_boundaries(name, ga, ya, ra, gb, yb, rb, total, red_a, red_b):
    """TG1-TG5: total red of each route and exact phase positions over two cycles."""
    cfg = parse_signal_config({
        "mode": "timed",
        "green_a": ga, "yellow_a": ya, "all_red_after_a": ra,
        "green_b": gb, "yellow_b": yb, "all_red_after_b": rb,
    })
    timer, timeline = make_timer(cfg)
    derived = timer.state(0)["derived"]
    assert derived["total_cycle_sec"] == total, name
    assert derived["red_a"] == red_a, name
    assert derived["red_b"] == red_b, name

    after_a_ms = (ga + ya) * 1000
    b_green_ms = (ga + ya + ra) * 1000
    all_red_b_start_ms = (ga + ya + ra + gb + yb) * 1000

    timer.advance(after_a_ms - 1)
    assert timer.phase == "A_YELLOW", name
    timer.advance(after_a_ms)
    assert timer.phase == ("ALL_RED_AFTER_A" if ra > 0 else "B_GREEN"), name

    if ra > 0:
        timer.advance(b_green_ms - 1)
        assert timer.phase != "B_GREEN", name
    timer.advance(b_green_ms)
    assert timer.phase == "B_GREEN", name
    assert timer.state(b_green_ms)["roads"]["B"]["remaining_ms"] == gb * 1000
    assert timer.state(b_green_ms)["roads"]["A"]["remaining_ms"] == (red_a - ra) * 1000

    # Chu kỳ 0: đếm ngược ngay tại mốc A hết vàng.
    st_a = timer.state(after_a_ms)
    assert st_a["roads"]["A"]["phase"] == "RED", name
    assert st_a["roads"]["A"]["remaining_ms"] == red_a * 1000, name
    if ra > 0:
        assert st_a["roads"]["B"]["phase"] == "RED", name
        assert st_a["roads"]["B"]["remaining_ms"] == ra * 1000, name
        assert timer.state(after_a_ms + 1)["roads"]["B"]["remaining_ms"] == ra * 1000 - 1, name
    else:
        assert st_a["roads"]["B"]["phase"] == "GREEN", name

    timer.advance(all_red_b_start_ms)
    assert timer.phase == ("ALL_RED_AFTER_B" if rb > 0 else "A_GREEN"), name
    st_b = timer.state(all_red_b_start_ms)
    if rb > 0:
        assert st_b["roads"]["B"]["phase"] == "RED", name
        assert st_b["roads"]["B"]["remaining_ms"] == red_b * 1000, name
        assert st_b["roads"]["A"]["remaining_ms"] == rb * 1000, name
    else:
        assert st_b["roads"]["A"]["phase"] == "GREEN", name

    # Chu kỳ 1: cùng mốc thời gian, cùng chênh lệch đếm ngược.
    cycle_ms = total * 1000
    if rb > 0:
        assert timer.advance(cycle_ms) == ["A_GREEN"], name
    assert timer.phase == "A_GREEN", name
    assert timer.state(cycle_ms)["cycle_elapsed_ms"] == 0
    st_a1 = timer.state(cycle_ms + after_a_ms)
    assert st_a1["roads"]["A"]["remaining_ms"] == red_a * 1000, name
    if ra > 0:
        assert st_a1["roads"]["B"]["remaining_ms"] == ra * 1000, name
        assert timer.state(cycle_ms + after_a_ms + 1)["roads"]["B"]["remaining_ms"] == ra * 1000 - 1, name
    st_b1 = timer.state(cycle_ms + all_red_b_start_ms)
    if rb > 0:
        assert st_b1["roads"]["B"]["remaining_ms"] == red_b * 1000, name
        assert st_b1["roads"]["A"]["remaining_ms"] == rb * 1000, name
    else:
        assert st_b1["roads"]["A"]["phase"] == "GREEN", name


def test_live_signal_config_requires_two_routes_a_then_b():
    from monitor.services.live_signal_timer import parse_live_signal_config

    good = parse_live_signal_config(SPEC_CASE)
    assert [p["id"] for p in good["phases"]] == ["A", "B"]
    assert good["green_a"] == 40 and good["all_red_after_b"] == 6

    three = {
        "mode": "timed",
        "phases": [
            {"id": "A", "green": 10, "yellow": 2, "allRedAfter": 2},
            {"id": "B", "green": 8, "yellow": 2, "allRedAfter": 1},
            {"id": "C", "green": 6, "yellow": 2, "allRedAfter": 3},
        ],
    }
    with pytest.raises(ValueError, match="A và B"):
        parse_live_signal_config(three)
    reversed_order = {
        "mode": "timed",
        "phases": [
            {"id": "B", "green": 8, "yellow": 2, "allRedAfter": 1},
            {"id": "A", "green": 10, "yellow": 2, "allRedAfter": 2},
        ],
    }
    with pytest.raises(ValueError, match="A và B"):
        parse_live_signal_config(reversed_order)
    # Manual phases stay valid.
    assert parse_live_signal_config({"mode": "manual", "phase": "ALL_YELLOW"})["phase"] == "ALL_YELLOW"
