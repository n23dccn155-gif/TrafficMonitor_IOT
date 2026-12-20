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
    timer.configure(no_red, 5200)
    assert timer.phase == "B_GREEN"
    assert timer.state(5200)["roads"]["B"]["remaining_ms"] == 4000


def test_restart_apply_mode_starts_fresh_cycle_from_a_green():
    timer, _ = make_timer(FAST_CASE)  # cycle = 15s (5+2+1+4+1+2)
    timer.advance(9000)
    assert timer.phase == "B_GREEN"

    restarted = parse_signal_config({**SPEC_CASE, "apply_mode": "restart"})
    timer.configure(restarted, 9000)
    st = timer.state(9000)
    assert st["phase"] == "A_GREEN"
    assert st["derived"]["total_cycle_sec"] == 73
    assert st["derived"]["red_a"] == 31
    assert st["derived"]["red_b"] == 51
    assert st["roads"]["A"] == {"phase": "GREEN", "remaining_ms": 40000}
    assert st["roads"]["B"] == {"phase": "RED", "remaining_ms": 45000}
    assert st["pending_config"] is None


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
    assert timer.phase == "A_GREEN"
    timer.advance(66000)
    assert timer.phase == "A_YELLOW"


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
