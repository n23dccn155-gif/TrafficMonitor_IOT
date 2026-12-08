"""Server-side traffic signal timer for live detection.

The rule engine reads phases from this timer instead of the Arduino, so every
phase change is recorded at the exact millisecond it was scheduled.

ALL_YELLOW (both roads flashing yellow) suspends violation evaluation while
vehicle detection continues. A requested phase takes effect immediately.
"""
from __future__ import annotations

from src.traffic_monitor.traffic_rules.schemas import SignalChange, SignalTimeline

from .arduino_signal_service import PHASES

PAUSE_PHASE = "ALL_YELLOW"
MANUAL_PHASES = PHASES - {"ALL_RED"}  # cả hai đỏ không còn là lựa chọn thủ công
CYCLE = ("A_GREEN", "A_YELLOW", "B_GREEN", "B_YELLOW")  # same order as signal.js
DURATION_LIMITS = {"a_green": (3, 120), "a_yellow": (1, 10), "b_green": (3, 120), "b_yellow": (1, 10)}


def parse_signal_config(data) -> dict:
    """Validate a signal config from the web: timed durations or one manual phase."""
    if not isinstance(data, dict):
        raise ValueError("Cấu hình đèn không hợp lệ")
    mode = data.get("mode")
    if mode == "manual":
        if data.get("phase") not in MANUAL_PHASES:
            raise ValueError("Tín hiệu đèn không hợp lệ")
        return {"mode": "manual", "phase": data["phase"]}
    if mode == "timed":
        config = {"mode": "timed"}
        for name, (lower, upper) in DURATION_LIMITS.items():
            value = data.get(name)
            if type(value) is not int or not lower <= value <= upper:
                raise ValueError(f"{name} phải trong khoảng {lower}-{upper} giây")
            config[name] = value
        return config
    raise ValueError("Chế độ đèn phải là timed hoặc manual")


class LiveSignalTimer:
    """Phase schedule on the run's clock (ms since detection started)."""

    def __init__(self, timeline: SignalTimeline, config: dict, now_ms: int = 0):
        self.timeline = timeline
        # Seed the schedule state so configure() can safely replay advance()
        # before the first configuration has been applied.
        self._steps = None
        self._next_change_ms = None
        self._step_index = 0
        self.configure(config, now_ms)

    def configure(self, config: dict, now_ms: int) -> None:
        """Apply a new signal configuration immediately.

        First replay every phase change already due on the current schedule so a
        late configure() never loses the timeline evidence before now_ms.
        """
        self.advance(now_ms)
        self._apply(config, now_ms)

    @property
    def paused(self) -> bool:
        """Both roads yellow: violation evaluation is suspended."""
        return self.phase == PAUSE_PHASE

    def _apply(self, config: dict, now_ms: int) -> None:
        self.mode = config["mode"]
        if self.mode == "timed":
            self._steps = [(phase, config[key] * 1000) for phase, key in zip(
                CYCLE, ("a_green", "a_yellow", "b_green", "b_yellow"))]
            self.durations = {key: config[key] for key in DURATION_LIMITS}
            phase = CYCLE[0]
        else:
            self._steps = None
            phase = config["phase"]
        self._next_change_ms = now_ms + self._steps[0][1] if self._steps else None
        self._step_index = 0
        self._record(now_ms, phase)

    @property
    def phase(self) -> str:
        return self.timeline.changes[-1].phase

    def _record(self, at_ms: int, phase: str) -> None:
        if self.timeline.changes and self.timeline.changes[-1].phase == phase:
            return
        seq = len(self.timeline.changes) + 1
        self.timeline.changes.append(SignalChange(at_video_ms=at_ms, phase=phase, source="timer", seq=seq))

    def advance(self, now_ms: int) -> list[str]:
        """Record every scheduled change up to now_ms at its exact time."""
        changed = []
        while self._steps and now_ms >= self._next_change_ms:
            at_ms = self._next_change_ms
            self._step_index = (self._step_index + 1) % len(self._steps)
            phase, duration = self._steps[self._step_index]
            self._next_change_ms = at_ms + duration
            self._record(at_ms, phase)
            changed.append(phase)
        return changed

    def state(self, now_ms: int) -> dict:
        remaining = max(0, self._next_change_ms - now_ms) if self._steps else 0
        state = {"mode": self.mode, "phase": self.phase, "remaining_ms": remaining,
                 "paused": self.paused, "warming_up": False}
        if self._steps:
            state["durations"] = dict(self.durations)
        return state
