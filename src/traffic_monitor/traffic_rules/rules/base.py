"""Base class for all traffic violation rules.
Implements the golden rule: strictly ONE event per vehicle track passage.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from enum import Enum
from typing import Dict, Optional, Tuple

from ..schemas import SceneConfig, SignalTimeline, TrackFrame, TrackObservation, ViolationEvent


class RuleState(Enum):
    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    LOCKED = "LOCKED"


class BaseRule(ABC):
    def __init__(self, rule_name: str, rule_run_id: str):
        self.rule_name = rule_name
        self.rule_run_id = rule_run_id
        # State key: (segment_id, track_id) -> RuleState
        self._states: Dict[Tuple[str, int], RuleState] = {}
        # Track history cache: (segment_id, track_id) -> Dict[str, Any]
        self._track_history: Dict[Tuple[str, int], dict] = {}

    def get_state(self, segment_id: str, track_id: int) -> RuleState:
        return self._states.get((segment_id, track_id), RuleState.PENDING)

    def set_state(self, segment_id: str, track_id: int, state: RuleState) -> None:
        self._states[(segment_id, track_id)] = state

    def is_locked(self, segment_id: str, track_id: int) -> bool:
        return self.get_state(segment_id, track_id) == RuleState.LOCKED

    def lock_track(self, segment_id: str, track_id: int) -> None:
        self.set_state(segment_id, track_id, RuleState.LOCKED)

    def reset(self) -> None:
        self._states.clear()
        self._track_history.clear()

    def prune(
        self,
        current_frame_index: int,
        current_ms: int,
        max_idle_frames: int = 600,
        max_idle_ms: int = 60_000,
    ) -> int:
        """Remove stale per-track history so long live runs do not leak memory."""
        stale_keys = []
        for key, hist in self._track_history.items():
            last_frame = hist.get("last_frame_index")
            last_ms = hist.get("prev_ms")
            if last_frame is not None and current_frame_index - last_frame > max_idle_frames:
                stale_keys.append(key)
            elif last_ms is not None and current_ms - last_ms > max_idle_ms:
                stale_keys.append(key)
        for key in stale_keys:
            self._track_history.pop(key, None)
        return len(stale_keys)

    @abstractmethod
    def evaluate(
        self,
        observation: TrackObservation,
        frame: TrackFrame,
        scene: SceneConfig,
        timeline: Optional[SignalTimeline],
    ) -> Optional[ViolationEvent]:
        """Evaluate single vehicle observation in frame.
        Must return ViolationEvent at most ONCE per track passage, then LOCK.
        """
        pass
