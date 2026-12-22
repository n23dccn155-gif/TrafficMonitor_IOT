"""Single-axis N-phase FSM schedule and countdown math for traffic signals."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Sequence, Tuple

from .schemas import VALID_SIGNAL_PHASES

VALID_PHASES = set(VALID_SIGNAL_PHASES)


@dataclass(frozen=True)
class PhaseConfig:
    """Single traffic signal phase in an extensible N-phase single-axis FSM."""

    id: str
    green: int
    yellow: int
    all_red_after: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "green": self.green,
            "yellow": self.yellow,
            "allRedAfter": self.all_red_after,
        }


@dataclass(frozen=True)
class FSMStep:
    """One atomic sequential state in the flattened single-axis FSM schedule."""

    phase_index: int
    phase_id: str
    state_name: str
    road_color: str  # "GREEN", "YELLOW", or "RED" (all-red clearance)
    start_ms: int
    end_ms: int
    duration_ms: int


@dataclass(frozen=True)
class FSMSchedule:
    """Precomputed single-axis FSM schedule with exact modular countdown math."""

    phases: Tuple[PhaseConfig, ...]
    steps: Tuple[FSMStep, ...]
    total_cycle_ms: int
    green_start_ms: Dict[str, int]
    red_ms: Dict[str, int]

    @property
    def total_cycle_sec(self) -> int:
        return self.total_cycle_ms // 1000

    @property
    def red_sec(self) -> Dict[str, int]:
        return {pid: ms // 1000 for pid, ms in self.red_ms.items()}

    def step_at(self, elapsed_ms: int) -> FSMStep:
        """Return the active FSM step for any cycle offset (handles wrap-around)."""
        offset = elapsed_ms % self.total_cycle_ms
        for step in self.steps:
            if step.start_ms <= offset < step.end_ms:
                return step
        return self.steps[0]

    def evaluate_at(self, elapsed_ms: int) -> Dict[str, Any]:
        """Compute active phase and exact remaining_ms for every road at cycle offset."""
        offset = elapsed_ms % self.total_cycle_ms
        cur = self.step_at(offset)
        roads: Dict[str, Dict[str, Any]] = {}
        for phase in self.phases:
            if phase.id == cur.phase_id and cur.road_color in ("GREEN", "YELLOW"):
                color = cur.road_color
                rem_ms = cur.end_ms - offset
            else:
                color = "RED"
                rem_ms = (self.green_start_ms[phase.id] - offset) % self.total_cycle_ms
                if rem_ms == 0:
                    rem_ms = self.total_cycle_ms
            roads[phase.id] = {
                "phase": color,
                "remaining_ms": rem_ms,
                "red_total_sec": self.red_ms[phase.id] // 1000,
            }
        return {
            "phase": cur.state_name,
            "step": cur,
            "cycle_elapsed_ms": offset,
            "total_cycle_ms": self.total_cycle_ms,
            "roads": roads,
        }


def validate_phases(
    phases: Sequence[PhaseConfig | Dict[str, Any]],
    *,
    max_green: int = 300,
    max_yellow: int = 30,
    max_all_red: int = 60,
) -> Tuple[PhaseConfig, ...]:
    """Validate an array of phases: green >= 1, yellow >= 1, allRedAfter >= 0 (strict ints)."""
    if not isinstance(phases, (list, tuple)) or len(phases) < 2:
        raise ValueError("Danh sách pha đèn phải có ít nhất 2 hướng")

    normalized: List[PhaseConfig] = []
    seen_ids = set()
    for item in phases:
        if isinstance(item, PhaseConfig):
            pid = item.id
            green = item.green
            yellow = item.yellow
            all_red_after = item.all_red_after
        elif isinstance(item, dict):
            pid = item.get("id")
            green = item.get("green")
            yellow = item.get("yellow")
            all_red_after = item.get("allRedAfter", item.get("all_red_after", 0))
        else:
            raise ValueError("Cấu hình pha không hợp lệ")

        if not isinstance(pid, str) or not pid.strip():
            raise ValueError("Mỗi pha đèn phải có id hợp lệ")
        pid = pid.strip().upper()
        if pid in seen_ids:
            raise ValueError(f"Trùng mã pha đèn: {pid}")
        seen_ids.add(pid)

        if type(green) is not int or not (1 <= green <= max_green):
            raise ValueError(f"green của pha {pid} phải là số nguyên trong khoảng 1-{max_green} giây")
        if type(yellow) is not int or not (1 <= yellow <= max_yellow):
            raise ValueError(f"yellow của pha {pid} phải là số nguyên trong khoảng 1-{max_yellow} giây")
        if type(all_red_after) is not int or not (0 <= all_red_after <= max_all_red):
            raise ValueError(
                f"allRedAfter của pha {pid} phải là số nguyên trong khoảng 0-{max_all_red} giây"
            )
        normalized.append(PhaseConfig(id=pid, green=green, yellow=yellow, all_red_after=all_red_after))

    return tuple(normalized)


def build_fsm_schedule(phases: Sequence[PhaseConfig | Dict[str, Any]]) -> FSMSchedule:
    """Build flattened single-axis FSM steps, skipping zero-duration ALL_RED clearance states."""
    validated = validate_phases(phases)
    steps: List[FSMStep] = []
    green_start_ms: Dict[str, int] = {}
    cursor_ms = 0

    for idx, p in enumerate(validated):
        green_start_ms[p.id] = cursor_ms

        g_ms = p.green * 1000
        steps.append(FSMStep(idx, p.id, f"{p.id}_GREEN", "GREEN", cursor_ms, cursor_ms + g_ms, g_ms))
        cursor_ms += g_ms

        y_ms = p.yellow * 1000
        steps.append(FSMStep(idx, p.id, f"{p.id}_YELLOW", "YELLOW", cursor_ms, cursor_ms + y_ms, y_ms))
        cursor_ms += y_ms

        if p.all_red_after > 0:
            r_ms = p.all_red_after * 1000
            steps.append(
                FSMStep(idx, p.id, f"ALL_RED_AFTER_{p.id}", "RED", cursor_ms, cursor_ms + r_ms, r_ms)
            )
            cursor_ms += r_ms

    red_ms = {
        p.id: cursor_ms - (p.green + p.yellow) * 1000
        for p in validated
    }
    return FSMSchedule(
        phases=validated,
        steps=tuple(steps),
        total_cycle_ms=cursor_ms,
        green_start_ms=green_start_ms,
        red_ms=red_ms,
    )
