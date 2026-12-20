"""Signal timeline generation and hardware controller interface.
Zero external dependency for logic and FakeSerialAdapter; optional pyserial for real hardware.
"""
from __future__ import annotations

import json
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .schemas import SignalChange, SignalTimeline, VALID_SIGNAL_PHASES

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


class TimelineGenerator:
    """Generates strictly safe single-axis FSM signal sequences with zero concurrent greens."""

    @staticmethod
    def generate_timed(
        duration_ms: int,
        a_green_sec: float = 10.0,
        b_green_sec: float = 10.0,
        yellow_sec: float = 3.0,
        all_red_sec: float = 2.0,
        video_id: str = "video.mp4",
        timeline_id: str = "timed_simulation",
        *,
        yellow_a_sec: Optional[float] = None,
        yellow_b_sec: Optional[float] = None,
        all_red_after_a_sec: Optional[float] = None,
        all_red_after_b_sec: Optional[float] = None,
        phases: Optional[Sequence[PhaseConfig | Dict[str, Any]]] = None,
    ) -> SignalTimeline:
        if phases is not None:
            schedule = build_fsm_schedule(phases)
            cycle_sequence = [(step.state_name, step.duration_ms) for step in schedule.steps]
        else:
            ya = yellow_sec if yellow_a_sec is None else yellow_a_sec
            yb = yellow_sec if yellow_b_sec is None else yellow_b_sec
            ara = all_red_sec if all_red_after_a_sec is None else all_red_after_a_sec
            arb = all_red_sec if all_red_after_b_sec is None else all_red_after_b_sec

            if any(t <= 0 for t in (a_green_sec, b_green_sec, ya, yb)):
                raise ValueError("Green and yellow durations must be strictly positive (> 0)")
            if any(t < 0 for t in (ara, arb)):
                raise ValueError("All-red clearance durations must be non-negative (>= 0)")
            if any(int(t * 1000) < 1 for t in (a_green_sec, b_green_sec, ya, yb)):
                # Sub-millisecond durations truncate to 0 and would loop forever.
                raise ValueError("All active phase durations must be at least 1 millisecond")
            if any(0 < t and int(t * 1000) < 1 for t in (ara, arb)):
                raise ValueError("Non-zero all-red durations must be at least 1 millisecond")

            raw_sequence = [
                ("A_GREEN", int(a_green_sec * 1000)),
                ("A_YELLOW", int(ya * 1000)),
                ("ALL_RED_AFTER_A", int(ara * 1000)),
                ("B_GREEN", int(b_green_sec * 1000)),
                ("B_YELLOW", int(yb * 1000)),
                ("ALL_RED_AFTER_B", int(arb * 1000)),
            ]
            cycle_sequence = [(phase, dur) for phase, dur in raw_sequence if dur > 0]

        # Verify safety invariant for standard 2-road phases
        if phases is None:
            for phase, _ in cycle_sequence:
                assert phase in VALID_PHASES, f"Invalid phase: {phase}"

        changes: List[SignalChange] = []
        t_ms = 0
        seq = 1

        while t_ms < duration_ms:
            for phase, duration in cycle_sequence:
                if t_ms >= duration_ms:
                    break
                changes.append(
                    SignalChange(
                        at_video_ms=t_ms,
                        phase=phase,
                        source="simulation",
                        seq=seq,
                    )
                )
                seq += 1
                t_ms += duration

        return SignalTimeline(
            timeline_id=timeline_id,
            version=1,
            video_id=video_id,
            mode="simulation",
            changes=changes,
        )

    @staticmethod
    def create_manual_transition(
        current_phase: str,
        requested_group: str,  # "A" or "B" or "ALL_RED"
        at_video_ms: int,
        yellow_sec: float = 3.0,
        all_red_sec: float = 2.0,
        start_seq: int = 1,
    ) -> List[SignalChange]:
        """Generate safe transition sequence between groups.
        Never transitions directly from A_GREEN to B_GREEN.
        """
        yellow_ms = int(yellow_sec * 1000)
        all_red_ms = int(all_red_sec * 1000)
        seq = start_seq
        t = at_video_ms
        changes: List[SignalChange] = []

        if requested_group == "A":
            if current_phase == "A_GREEN":
                return changes
            if current_phase in ("B_GREEN", "B_YELLOW"):
                if current_phase == "B_GREEN":
                    changes.append(SignalChange(at_video_ms=t, phase="B_YELLOW", source="manual_annotation", seq=seq))
                    seq += 1
                    t += yellow_ms
                changes.append(SignalChange(at_video_ms=t, phase="ALL_RED", source="manual_annotation", seq=seq))
                seq += 1
                t += all_red_ms
            changes.append(SignalChange(at_video_ms=t, phase="A_GREEN", source="manual_annotation", seq=seq))

        elif requested_group == "B":
            if current_phase == "B_GREEN":
                return changes
            if current_phase in ("A_GREEN", "A_YELLOW"):
                if current_phase == "A_GREEN":
                    changes.append(SignalChange(at_video_ms=t, phase="A_YELLOW", source="manual_annotation", seq=seq))
                    seq += 1
                    t += yellow_ms
                changes.append(SignalChange(at_video_ms=t, phase="ALL_RED", source="manual_annotation", seq=seq))
                seq += 1
                t += all_red_ms
            changes.append(SignalChange(at_video_ms=t, phase="B_GREEN", source="manual_annotation", seq=seq))

        elif requested_group in ("ALL_RED", "STOP"):
            if current_phase == "A_GREEN":
                changes.append(SignalChange(at_video_ms=t, phase="A_YELLOW", source="manual_annotation", seq=seq))
                seq += 1
                t += yellow_ms
            elif current_phase == "B_GREEN":
                changes.append(SignalChange(at_video_ms=t, phase="B_YELLOW", source="manual_annotation", seq=seq))
                seq += 1
                t += yellow_ms
            changes.append(SignalChange(at_video_ms=t, phase="ALL_RED", source="manual_annotation", seq=seq))

        return changes


class SignalController(ABC):
    @abstractmethod
    def send_phase(self, phase: str, command_id: int) -> dict:
        pass

    @abstractmethod
    def is_connected(self) -> bool:
        pass


class FakeSerialAdapter(SignalController):
    """Simulates Arduino Uno serial ACK communication for automated testing."""

    def __init__(self, simulate_disconnect: bool = False):
        self.connected = not simulate_disconnect
        self.last_phase = "ALL_RED"
        self.seq = 0

    def is_connected(self) -> bool:
        return self.connected

    def send_phase(self, phase: str, command_id: int) -> dict:
        if not self.connected:
            return {"command_id": command_id, "status": "ERROR", "error": "Serial disconnected"}
        if phase not in VALID_PHASES:
            return {"command_id": command_id, "status": "REJECTED", "error": f"Invalid phase: {phase}"}

        self.seq += 1
        self.last_phase = phase
        return {
            "command_id": command_id,
            "seq": self.seq,
            "phase": phase,
            "t_ms": int(time.time() * 1000) % 1000000,
            "status": "ACK",
        }


class PySerialAdapter(SignalController):
    """Hardware serial adapter for real Arduino Uno R3 via USB COM port."""

    def __init__(self, port: str = "COM3", baudrate: int = 9600, timeout: float = 1.0):
        self.port = port
        self.baudrate = baudrate
        self.timeout = timeout
        self.ser = None
        self._try_connect()

    def _try_connect(self) -> bool:
        try:
            import serial  # type: ignore

            self.ser = serial.Serial(self.port, self.baudrate, timeout=self.timeout)
            time.sleep(2.0)  # Allow Arduino bootloader reset
            self.ser.reset_input_buffer()
            return True
        except Exception:
            self.ser = None
            return False

    def is_connected(self) -> bool:
        return self.ser is not None and self.ser.is_open

    def close(self) -> None:
        """Release the COM port so another process can open it."""
        try:
            if self.ser is not None and self.ser.is_open:
                self.ser.close()
        finally:
            self.ser = None

    def send_phase(self, phase: str, command_id: int) -> dict:
        if phase not in VALID_PHASES:
            return {"command_id": command_id, "status": "REJECTED", "error": f"Invalid phase: {phase}"}
        if not self.is_connected():
            if not self._try_connect():
                return {"command_id": command_id, "status": "ERROR", "error": "Hardware serial not connected"}

        try:
            # Text protocol synchronized with traffic_signal.ino: "MANUAL <PHASE>".
            self.ser.reset_input_buffer()
            self.ser.write(f"MANUAL {phase}\n".encode("utf-8"))
            line = self.ser.readline().decode("utf-8", errors="replace").strip()
            if not line:
                return {"command_id": command_id, "status": "TIMEOUT", "error": "No ACK received"}
            if not line.startswith("STATE "):
                return {"command_id": command_id, "status": "ERROR", "error": line}
            return {"command_id": command_id, "status": "ACK", "phase": phase, "response": line}
        except Exception as e:
            return {"command_id": command_id, "status": "ERROR", "error": str(e)}
