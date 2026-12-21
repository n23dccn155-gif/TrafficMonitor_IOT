"""Server-side single-axis FSM traffic signal timer for live detection.

The rule engine reads phases from this timer instead of the Arduino, so every
phase change is recorded at the exact millisecond it was scheduled.

Timed mode uses a single central monotonic clock driving a sequential FSM built
from an extensible array of phases (e.g. A, B -> 6 states):
    A_GREEN -> A_YELLOW -> ALL_RED_AFTER_A -> B_GREEN -> B_YELLOW -> ALL_RED_AFTER_B

Zero-duration ALL_RED clearance states are skipped cleanly with no wasted tick.
Independent red durations (red_a / red_b) are disallowed and derived automatically:
    red[i] = total_cycle - (green[i] + yellow[i])

Manual ALL_YELLOW (both roads flashing yellow) suspends violation evaluation while
vehicle detection continues.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from src.traffic_monitor.traffic_rules.schemas import (
    SignalChange,
    SignalTimeline,
    roads_for_phase,
)
from src.traffic_monitor.traffic_rules.signal_controller import (
    FSMSchedule,
    PhaseConfig,
    build_fsm_schedule,
    validate_phases,
)

PAUSE_PHASE = "ALL_YELLOW"
MANUAL_PHASES = {"A_GREEN", "A_YELLOW", "B_GREEN", "B_YELLOW", "ALL_YELLOW"}
DURATION_LIMITS = {
    "green_a": (1, 300),
    "yellow_a": (1, 30),
    "all_red_after_a": (0, 60),
    "green_b": (1, 300),
    "yellow_b": (1, 30),
    "all_red_after_b": (0, 60),
}
AUTO_COMMAND_ORDER = (
    "green_a",
    "yellow_a",
    "all_red_after_a",
    "green_b",
    "yellow_b",
    "all_red_after_b",
)
FORBIDDEN_RED_KEYS = ("red_a", "red_b", "a_red", "b_red", "redA", "redB")
VALID_APPLY_MODES = {"next_cycle", "immediate", "restart"}


def _flat_durations_from_phases(phases: tuple[PhaseConfig, ...]) -> Optional[Dict[str, int]]:
    by_id = {p.id: p for p in phases}
    if "A" in by_id and "B" in by_id and len(phases) == 2:
        a, b = by_id["A"], by_id["B"]
        return {
            "green_a": a.green,
            "yellow_a": a.yellow,
            "all_red_after_a": a.all_red_after,
            "green_b": b.green,
            "yellow_b": b.yellow,
            "all_red_after_b": b.all_red_after,
        }
    return None


def _derived_from_schedule(schedule: FSMSchedule) -> Dict[str, Any]:
    red_sec = schedule.red_sec
    derived: Dict[str, Any] = {
        "total_cycle_sec": schedule.total_cycle_sec,
        "red_sec": red_sec,
    }
    if "A" in red_sec:
        derived["red_a"] = red_sec["A"]
    if "B" in red_sec:
        derived["red_b"] = red_sec["B"]
    return derived


def parse_signal_config(data: Any) -> dict:
    """Validate a single-axis FSM timed config or one manual phase."""
    if not isinstance(data, dict):
        raise ValueError("Cấu hình đèn không hợp lệ")
    mode = data.get("mode")
    if mode == "manual":
        if data.get("phase") not in MANUAL_PHASES:
            raise ValueError("Tín hiệu đèn không hợp lệ")
        return {"mode": "manual", "phase": data["phase"]}

    if mode == "timed":
        for bad_key in FORBIDDEN_RED_KEYS:
            if bad_key in data:
                raise ValueError(
                    f"Không được cấu hình {bad_key} độc lập; thời gian đèn đỏ được tự động tính."
                )

        apply_mode = data.get("apply_mode", "next_cycle")
        if apply_mode not in VALID_APPLY_MODES:
            raise ValueError("apply_mode phải là 'next_cycle', 'immediate' hoặc 'restart'")

        if "phases" in data:
            validated = validate_phases(data["phases"])
        else:
            parsed_flat: Dict[str, int] = {}
            for name in AUTO_COMMAND_ORDER:
                lower, upper = DURATION_LIMITS[name]
                value = data.get(name)
                if type(value) is not int or not (lower <= value <= upper):
                    raise ValueError(f"{name} phải là số nguyên trong khoảng {lower}-{upper} giây")
                parsed_flat[name] = value
            validated = validate_phases(
                [
                    {
                        "id": "A",
                        "green": parsed_flat["green_a"],
                        "yellow": parsed_flat["yellow_a"],
                        "allRedAfter": parsed_flat["all_red_after_a"],
                    },
                    {
                        "id": "B",
                        "green": parsed_flat["green_b"],
                        "yellow": parsed_flat["yellow_b"],
                        "allRedAfter": parsed_flat["all_red_after_b"],
                    },
                ]
            )

        result: Dict[str, Any] = {
            "mode": "timed",
            "apply_mode": apply_mode,
            "phases": [p.to_dict() for p in validated],
        }
        flat = _flat_durations_from_phases(validated)
        if flat is not None:
            result.update(flat)
        return result

    raise ValueError("Chế độ đèn phải là timed hoặc manual")


def parse_live_signal_config(data: Any) -> dict:
    """Parse config for this intersection's live session: exactly two routes A then B.

    The shared FSM still supports 3+ phases (see build_fsm_schedule); this edge only
    constrains what a live session may load so the Huy06 two-route logic stays intact.
    """
    parsed = parse_signal_config(data)
    if parsed["mode"] == "timed":
        phases = parsed.get("phases") or []
        if [p.get("id") for p in phases] != ["A", "B"]:
            raise ValueError("Phiên live chỉ hỗ trợ hai tuyến A và B theo đúng thứ tự A rồi B")
    return parsed


STATE_ROAD_SEPARATOR = "ALL_RED_AFTER_"


def state_road(state_name: str) -> Optional[str]:
    """Return the route id a phase name belongs to (A_GREEN -> A, ALL_RED_AFTER_B -> B)."""
    if state_name.startswith(STATE_ROAD_SEPARATOR):
        return state_name[len(STATE_ROAD_SEPARATOR):]
    for suffix in ("_GREEN", "_YELLOW"):
        if state_name.endswith(suffix):
            return state_name[: -len(suffix)]
    return None


class LiveSignalTimer:
    """Single-axis FSM phase schedule on the run's monotonic clock (ms since start)."""

    def __init__(self, timeline: SignalTimeline, config: dict, now_ms: int = 0):
        self.timeline = timeline
        self.mode: str = "timed"
        self._schedule: Optional[FSMSchedule] = None
        self._active_config: Optional[dict] = None
        self._pending_schedule: Optional[FSMSchedule] = None
        self._pending_config: Optional[dict] = None
        self._cycle_start_ms: int = 0
        self._step_index: int = 0
        self._step_end_ms: int = 0
        # Safe handoff before a forced restart: e.g. B_YELLOW -> ALL_RED_AFTER_B -> A_GREEN.
        # Entries are (phase_name, duration_ms); the first entry is the active one.
        self._prelude: Optional[List[tuple[str, int]]] = None
        self._prelude_boundary_ms: int = 0
        self._prelude_resume_phase: Optional[str] = None
        self.durations: Optional[Dict[str, int]] = None
        self.configure(config, now_ms)

    def configure(self, config: dict, now_ms: int, *, protect_hardware: bool = True) -> None:
        """Apply a signal configuration, preserving active clearances for physical lamps.

        First replay every phase change already due on the current schedule so a
        late configure() never loses timeline evidence before now_ms.
        """
        self.advance(now_ms)
        self._apply(config, now_ms, protect_hardware=protect_hardware)

    @property
    def paused(self) -> bool:
        """Manual ALL_YELLOW (flashing both roads): violation evaluation is suspended."""
        return self.phase == PAUSE_PHASE

    @property
    def has_pending_config(self) -> bool:
        return self._pending_schedule is not None

    def _find_safe_resume_step(
        self,
        new_schedule: FSMSchedule,
        prev_state_name: str,
        prev_phase_id: str,
        elapsed_in_step: int,
    ) -> tuple[int, int]:
        """Return (step_index, clamped_elapsed_in_step) when applying config immediately."""
        for idx, step in enumerate(new_schedule.steps):
            if step.state_name == prev_state_name:
                if elapsed_in_step < step.duration_ms:
                    return idx, elapsed_in_step
                next_idx = (idx + 1) % len(new_schedule.steps)
                return next_idx, 0

        # Current state was an ALL_RED_AFTER_<id> whose new duration became 0.
        # Advance cleanly to the NEXT phase's GREEN state in FSM order.
        if prev_state_name.startswith("ALL_RED_AFTER_"):
            phase_ids = [p.id for p in new_schedule.phases]
            if prev_phase_id in phase_ids:
                next_phase_id = phase_ids[(phase_ids.index(prev_phase_id) + 1) % len(phase_ids)]
                for idx, step in enumerate(new_schedule.steps):
                    if step.phase_id == next_phase_id and step.road_color == "GREEN":
                        return idx, 0

        return 0, 0

    def _build_safe_prelude(
        self,
        new_schedule: FSMSchedule,
        prev_phase: Optional[str],
        prev_mode: str,
        prev_schedule: Optional[FSMSchedule],
        prev_cycle_start: int,
        prev_step_index: int,
        now_ms: int,
    ) -> Optional[List[tuple[str, int]]]:
        """Phases to run before a fresh cycle starts, when the current lamp conflicts.

        - GREEN on another route: finish with that route's yellow, then its configured
          all-red clearance, then the new cycle.
        - YELLOW: finish the remaining yellow (timed) or one configured yellow (manual),
          then that route's configured all-red clearance, then the new cycle.
        - An ongoing timed clearance is handled separately by _apply.
        """
        if not prev_phase:
            return None
        first_step = new_schedule.steps[0]
        if prev_phase == first_step.state_name:
            return None
        prev_road = state_road(prev_phase)
        if prev_road is None:
            return None
        color = "GREEN" if prev_phase.endswith("_GREEN") else (
            "YELLOW" if prev_phase.endswith("_YELLOW") else "RED"
        )
        if color == "RED":
            return None
        if color == "GREEN" and prev_road == first_step.phase_id:
            return None
        cfg_phase = next((p for p in new_schedule.phases if p.id == prev_road), None)
        if cfg_phase is None:
            return None
        prelude: List[tuple[str, int]] = []
        if color == "GREEN":
            yellow_ms = cfg_phase.yellow * 1000
            if yellow_ms > 0:
                prelude.append((f"{prev_road}_YELLOW", yellow_ms))
        else:
            remaining_ms = cfg_phase.yellow * 1000
            if (
                prev_mode == "timed"
                and prev_schedule is not None
                and prev_phase.endswith("_YELLOW")
                and prev_step_index < len(prev_schedule.steps)
            ):
                prev_step = prev_schedule.steps[prev_step_index]
                if prev_step.state_name == prev_phase:
                    remaining_ms = max(0, prev_cycle_start + prev_step.end_ms - now_ms)
            if remaining_ms > 0:
                prelude.append((prev_phase, remaining_ms))
        if cfg_phase.all_red_after > 0:
            prelude.append((f"{STATE_ROAD_SEPARATOR}{prev_road}", cfg_phase.all_red_after * 1000))
        return prelude or None

    def _apply(self, config: dict, now_ms: int, *, protect_hardware: bool) -> None:
        if config["mode"] == "manual":
            self._prelude = None
            self.mode = "manual"
            self._schedule = None
            self._active_config = None
            self._pending_schedule = None
            self._pending_config = None
            self.durations = None
            self._cycle_start_ms = now_ms
            self._step_index = 0
            self._step_end_ms = 0
            self._record(now_ms, config["phase"])
            return

        # Timed mode (single-axis FSM)
        new_schedule = build_fsm_schedule(config["phases"])
        apply_mode = config.get("apply_mode", "next_cycle")

        # A virtual clock can be aligned to a visible external signal immediately.
        if not protect_hardware and apply_mode == "restart":
            self._prelude = None

        # A safe handoff is already running: swap the target schedule but keep the
        # remaining yellow/all-red wait untouched, so repeated applies never shorten it.
        if self._prelude is not None and apply_mode != "next_cycle":
            if apply_mode == "restart":
                self._prelude_resume_phase = None
            self.mode = "timed"
            self._pending_schedule = None
            self._pending_config = None
            self._schedule = new_schedule
            self._active_config = dict(config)
            self.durations = _flat_durations_from_phases(new_schedule.phases)
            return

        # Defer smoothly to start of next cycle if already running in timed mode.
        if self.mode == "timed" and self._schedule is not None and apply_mode == "next_cycle":
            self._pending_schedule = new_schedule
            self._pending_config = dict(config)
            return

        # Immediate apply (or transitioning from manual -> timed).
        prev_schedule = self._schedule
        prev_idx = self._step_index
        prev_cycle_start = self._cycle_start_ms
        prev_phase = self.timeline.changes[-1].phase if self.timeline.changes else None
        prev_mode = self.mode
        active_clearance = (
            protect_hardware and prev_schedule is not None
            and prev_phase is not None and prev_phase.startswith(STATE_ROAD_SEPARATOR)
        )

        self.mode = "timed"
        self._pending_schedule = None
        self._pending_config = None
        self._prelude = None
        self._prelude_resume_phase = None

        # Immediate safe resume (clamp elapsed) vs restart (fresh cycle at A_GREEN)
        # vs transitioning from manual -> timed.
        if prev_schedule is not None and apply_mode == "immediate" and not active_clearance:
            prev_step = prev_schedule.steps[prev_idx]
            prev_step_start_ms = prev_cycle_start + prev_step.start_ms
            elapsed_in_step = max(0, now_ms - prev_step_start_ms)
            new_idx, clamped_elapsed = self._find_safe_resume_step(
                new_schedule,
                prev_step.state_name,
                prev_step.phase_id,
                elapsed_in_step,
            )
            new_step = new_schedule.steps[new_idx]
            self._schedule = new_schedule
            self._active_config = dict(config)
            self._step_index = new_idx
            self._cycle_start_ms = now_ms - (new_step.start_ms + clamped_elapsed)
            self._step_end_ms = self._cycle_start_ms + new_step.end_ms
            self.durations = _flat_durations_from_phases(new_schedule.phases)
            self._record(now_ms, new_step.state_name)
        else:
            prelude = None
            if active_clearance:
                prelude = [(prev_phase, self._step_end_ms - now_ms)]
                if apply_mode == "immediate":
                    next_idx = (prev_idx + 1) % len(prev_schedule.steps)
                    self._prelude_resume_phase = prev_schedule.steps[next_idx].state_name
            elif protect_hardware:
                prelude = self._build_safe_prelude(
                    new_schedule, prev_phase, prev_mode, prev_schedule,
                    prev_cycle_start, prev_idx, now_ms,
                )
            self._schedule = new_schedule
            self._active_config = dict(config)
            self.durations = _flat_durations_from_phases(new_schedule.phases)
            if prelude:
                self._prelude = prelude
                self._prelude_boundary_ms = now_ms + prelude[0][1]
                self._step_index = 0
                self._cycle_start_ms = now_ms
                self._step_end_ms = now_ms
                self._record(now_ms, prelude[0][0])
            else:
                self._step_index = 0
                self._cycle_start_ms = now_ms
                first_step = new_schedule.steps[0]
                self._step_end_ms = now_ms + first_step.duration_ms
                self._record(now_ms, first_step.state_name)

    def _prelude_resume_index(self) -> int:
        return next(
            (idx for idx, step in enumerate(self._schedule.steps)
             if step.state_name == self._prelude_resume_phase),
            0,
        )

    @property
    def phase(self) -> str:
        return self.timeline.changes[-1].phase

    def _record(self, at_ms: int, phase: str) -> None:
        if self.timeline.changes and self.timeline.changes[-1].phase == phase:
            return
        seq = len(self.timeline.changes) + 1
        self.timeline.changes.append(
            SignalChange(at_video_ms=at_ms, phase=phase, source="timer", seq=seq)
        )

    def advance(self, now_ms: int) -> List[str]:
        """Record every scheduled FSM transition up to now_ms at its exact millisecond."""
        changed: List[str] = []
        while True:
            if self._prelude is not None:
                if now_ms < self._prelude_boundary_ms:
                    break
                boundary_ms = self._prelude_boundary_ms
                self._prelude.pop(0)
                if self._prelude:
                    next_phase, next_duration = self._prelude[0]
                    self._prelude_boundary_ms = boundary_ms + next_duration
                    previous = self.phase
                    self._record(boundary_ms, next_phase)
                    if next_phase != previous:
                        changed.append(next_phase)
                else:
                    # Anchor the selected step at the end of the clearance.
                    self._prelude = None
                    self._step_index = self._prelude_resume_index()
                    step = self._schedule.steps[self._step_index]
                    self._cycle_start_ms = boundary_ms - step.start_ms
                    self._step_end_ms = boundary_ms + step.duration_ms
                    previous = self.phase
                    self._record(boundary_ms, step.state_name)
                    if step.state_name != previous:
                        changed.append(step.state_name)
                continue
            if self._schedule is None or now_ms < self._step_end_ms:
                break
            boundary_ms = self._step_end_ms
            if self._step_index + 1 < len(self._schedule.steps):
                self._step_index += 1
            else:
                # End of cycle: seamlessly swap in pendingConfig if queued.
                if self._pending_schedule is not None:
                    self._schedule = self._pending_schedule
                    self._active_config = self._pending_config
                    self._pending_schedule = None
                    self._pending_config = None
                    self.durations = _flat_durations_from_phases(self._schedule.phases)
                self._step_index = 0
                self._cycle_start_ms = boundary_ms

            step = self._schedule.steps[self._step_index]
            self._step_end_ms = boundary_ms + step.duration_ms
            previous = self.phase
            self._record(boundary_ms, step.state_name)
            if step.state_name != previous:
                changed.append(step.state_name)
        return changed

    def state(self, now_ms: int) -> dict:
        if self._prelude is not None and self._schedule is not None:
            cur_phase, _ = self._prelude[0]
            remaining_cur = max(0, self._prelude_boundary_ms - now_ms)
            future_ms = sum(duration for _, duration in self._prelude[1:])
            total_handoff_ms = remaining_cur + future_ms
            cur_road = state_road(cur_phase)
            resume_offset = self._schedule.steps[self._prelude_resume_index()].start_ms
            roads: Dict[str, Any] = {}
            for p in self._schedule.phases:
                if p.id == cur_road and cur_phase.endswith("_GREEN"):
                    roads[p.id] = {"phase": "GREEN", "remaining_ms": remaining_cur}
                elif p.id == cur_road and cur_phase.endswith("_YELLOW"):
                    roads[p.id] = {"phase": "YELLOW", "remaining_ms": remaining_cur}
                else:
                    to_green = (self._schedule.green_start_ms[p.id] - resume_offset) % self._schedule.total_cycle_ms
                    rem = total_handoff_ms + to_green
                    roads[p.id] = {"phase": "RED", "remaining_ms": rem}
            result: Dict[str, Any] = {
                "mode": self.mode,
                "phase": self.phase,
                "remaining_ms": min(info["remaining_ms"] for info in roads.values()),
                "roads": roads,
                "paused": False,
                "warming_up": False,
                "phases": [p.to_dict() for p in self._schedule.phases],
                "derived": _derived_from_schedule(self._schedule),
                "cycle_elapsed_ms": 0,
                "total_cycle_ms": self._schedule.total_cycle_ms,
                "pending_config": None,
            }
            if self.durations is not None:
                result["durations"] = dict(self.durations)
            return result
        if self._schedule is not None:
            elapsed_ms = max(0, now_ms - self._cycle_start_ms)
            ev = self._schedule.evaluate_at(elapsed_ms)
            roads = {
                pid: {"phase": info["phase"], "remaining_ms": info["remaining_ms"]}
                for pid, info in ev["roads"].items()
            }
            min_rem = min(info["remaining_ms"] for info in ev["roads"].values())
            pending_info: Optional[Dict[str, Any]] = None
            if self._pending_schedule is not None:
                pending_info = {
                    "phases": [p.to_dict() for p in self._pending_schedule.phases],
                    "derived": _derived_from_schedule(self._pending_schedule),
                }
                pending_flat = _flat_durations_from_phases(self._pending_schedule.phases)
                if pending_flat is not None:
                    pending_info["durations"] = pending_flat

            result: Dict[str, Any] = {
                "mode": self.mode,
                "phase": self.phase,
                "remaining_ms": min_rem,
                "roads": roads,
                "paused": self.paused,
                "warming_up": False,
                "phases": [p.to_dict() for p in self._schedule.phases],
                "derived": _derived_from_schedule(self._schedule),
                "cycle_elapsed_ms": ev["cycle_elapsed_ms"],
                "total_cycle_ms": ev["total_cycle_ms"],
                "pending_config": pending_info,
            }
            if self.durations is not None:
                result["durations"] = dict(self.durations)
            return result

        roads_tuple = roads_for_phase(self.phase) or ("RED", "RED")
        return {
            "mode": self.mode,
            "phase": self.phase,
            "remaining_ms": 0,
            "roads": {
                "A": {"phase": roads_tuple[0], "remaining_ms": 0},
                "B": {"phase": roads_tuple[1], "remaining_ms": 0},
            },
            "paused": self.paused,
            "warming_up": False,
            "pending_config": None,
        }
