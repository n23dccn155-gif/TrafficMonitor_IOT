"""Traffic Rule Engine.
Evaluates tracks against scene configuration and signal timeline to produce violation events.
Zero Django dependency.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Iterator, List, Optional

from .rules.lane_crossing import LaneEncroachmentRule
from .rules.red_light import RedLightRule
from .rules.wrong_way import WrongWayRule
from .schemas import SceneConfig, SignalTimeline, TrackFrame, ViolationEvent


class RuleEngine:
    def __init__(
        self,
        scene: SceneConfig,
        timeline: Optional[SignalTimeline] = None,
        rule_run_id: str = "run_default",
        wrong_way_min_frames: int = 3,
        wrong_way_min_displacement_px: float = 20.0,
        wrong_way_angle_threshold_deg: float = 120.0,
        wrong_way_max_gap_ms: Optional[int] = None,
        wrong_way_forward_jitter_px: float = 4.0,
        wrong_way_max_history_points: int = 20,
        wrong_way_center_fallback: bool = False,
        wrong_way_region_hysteresis_px: float = 0.0,
        wrong_way_min_center_displacement_px: float = 0.0,
        wrong_way_max_stationary_iou: Optional[float] = None,
        wrong_way_max_step_px: Optional[float] = None,
        wrong_way_instant_displacement_px: Optional[float] = None,
        wrong_way_instant_angle_threshold_deg: float = 125.0,
        wrong_way_preserve_transition_anchor: bool = False,
        wrong_way_use_bbox_center: bool = False,
        wrong_way_accept_visual_tracked: bool = False,
        lane_min_frames: int = 3,
        lane_buffer_distance_px: float = 8.0,
        lane_max_gap_ms: Optional[int] = None,
        lane_center_fallback: bool = False,
        lane_min_center_displacement_px: float = 0.0,
        lane_max_stationary_iou: Optional[float] = None,
        lane_max_step_px: Optional[float] = None,
        lane_use_bbox_center: bool = False,
        lane_instant_crossing_buffer_px: Optional[float] = None,
        lane_accept_visual_tracked: bool = False,
        red_light_max_gap_ms: int = 1500,
        red_light_min_penetration_px: float = 0.0,
        red_light_allow_opposite_lane_entry: bool = True,
        red_light_stop_line_margin_px: float = 18.0,
        red_light_min_center_displacement_px: float = 0.0,
        red_light_max_stationary_iou: Optional[float] = None,
        red_light_max_step_px: Optional[float] = None,
        red_light_require_same_road_destination: bool = False,
        red_light_accept_visual_tracked: bool = False,
        max_frame_gap: int = 1,
        rearm_cooldown_ms: Optional[int] = None,
    ):
        self.scene = scene
        self.timeline = timeline
        self.rule_run_id = rule_run_id

        # Instantiate 3 rules
        self.rules = [
            WrongWayRule(
                rule_run_id=rule_run_id,
                min_displacement_px=wrong_way_min_displacement_px,
                min_consecutive_frames=wrong_way_min_frames,
                angle_threshold_deg=wrong_way_angle_threshold_deg,
                max_frame_gap=max_frame_gap,
                max_gap_ms=wrong_way_max_gap_ms,
                forward_jitter_px=wrong_way_forward_jitter_px,
                max_history_points=wrong_way_max_history_points,
                center_fallback=wrong_way_center_fallback,
                region_hysteresis_px=wrong_way_region_hysteresis_px,
                min_center_displacement_px=wrong_way_min_center_displacement_px,
                max_stationary_iou=wrong_way_max_stationary_iou,
                max_step_px=wrong_way_max_step_px,
                instant_displacement_px=wrong_way_instant_displacement_px,
                instant_angle_threshold_deg=wrong_way_instant_angle_threshold_deg,
                preserve_transition_anchor=wrong_way_preserve_transition_anchor,
                use_bbox_center=wrong_way_use_bbox_center,
                accept_visual_tracked=wrong_way_accept_visual_tracked,
                rearm_cooldown_ms=rearm_cooldown_ms,
            ),
            LaneEncroachmentRule(
                rule_run_id=rule_run_id,
                buffer_distance_px=lane_buffer_distance_px,
                min_consecutive_frames=lane_min_frames,
                max_frame_gap=max_frame_gap,
                max_gap_ms=lane_max_gap_ms,
                center_fallback=lane_center_fallback,
                min_center_displacement_px=lane_min_center_displacement_px,
                max_stationary_iou=lane_max_stationary_iou,
                max_step_px=lane_max_step_px,
                use_bbox_center=lane_use_bbox_center,
                instant_crossing_buffer_px=lane_instant_crossing_buffer_px,
                accept_visual_tracked=lane_accept_visual_tracked,
                rearm_cooldown_ms=rearm_cooldown_ms,
            ),
            RedLightRule(
                rule_run_id=rule_run_id,
                max_gap_ms=red_light_max_gap_ms,
                min_penetration_px=red_light_min_penetration_px,
                allow_opposite_lane_entry=red_light_allow_opposite_lane_entry,
                stop_line_margin_px=red_light_stop_line_margin_px,
                min_center_displacement_px=red_light_min_center_displacement_px,
                max_stationary_iou=red_light_max_stationary_iou,
                max_step_px=red_light_max_step_px,
                require_same_road_destination=red_light_require_same_road_destination,
                accept_visual_tracked=red_light_accept_visual_tracked,
                rearm_cooldown_ms=rearm_cooldown_ms,
            ),
        ]
        self._emitted_event_ids = set()
        self._manual_control = False
        self._frame_counter = 0

    @classmethod
    def for_live(
        cls,
        scene: SceneConfig,
        timeline: Optional[SignalTimeline] = None,
        rule_run_id: str = "run_default",
    ) -> "RuleEngine":
        """Build a RuleEngine tuned for real-time DroidCam / MP4-as-Live streams."""
        return cls(
            scene,
            timeline,
            rule_run_id=rule_run_id,
            wrong_way_min_frames=2,
            wrong_way_min_displacement_px=16.0,
            wrong_way_angle_threshold_deg=115.0,
            wrong_way_max_gap_ms=2000,
            wrong_way_forward_jitter_px=4.0,
            wrong_way_max_history_points=60,
            wrong_way_center_fallback=False,
            wrong_way_region_hysteresis_px=2.0,
            wrong_way_min_center_displacement_px=14.0,
            wrong_way_max_stationary_iou=0.82,
            wrong_way_max_step_px=260.0,
            wrong_way_instant_displacement_px=18.0,
            wrong_way_instant_angle_threshold_deg=125.0,
            wrong_way_preserve_transition_anchor=True,
            wrong_way_use_bbox_center=False,
            wrong_way_accept_visual_tracked=True,
            lane_min_frames=2,
            lane_buffer_distance_px=5.0,
            lane_max_gap_ms=2000,
            lane_center_fallback=False,
            lane_min_center_displacement_px=12.0,
            lane_max_stationary_iou=0.84,
            lane_max_step_px=260.0,
            lane_use_bbox_center=False,
            lane_instant_crossing_buffer_px=5.0,
            lane_accept_visual_tracked=True,
            red_light_max_gap_ms=2200,
            red_light_min_penetration_px=8.0,
            red_light_allow_opposite_lane_entry=True,
            red_light_stop_line_margin_px=18.0,
            red_light_min_center_displacement_px=14.0,
            red_light_max_stationary_iou=0.82,
            red_light_max_step_px=260.0,
            red_light_require_same_road_destination=True,
            red_light_accept_visual_tracked=True,
            max_frame_gap=2,
            rearm_cooldown_ms=3000,
        )

    def reset(self) -> None:
        self._emitted_event_ids.clear()
        self._manual_control = False
        self._frame_counter = 0
        for r in self.rules:
            r.reset()

    def process_frame(self, frame: TrackFrame) -> List[ViolationEvent]:
        manual_control = bool(self.timeline and self.timeline.get_phase_at(frame.video_timestamp_ms) == "ALL_YELLOW")
        if manual_control != self._manual_control:
            for rule in self.rules:
                rule.reset()
            self._manual_control = manual_control
        if manual_control:
            return []
        self._frame_counter += 1
        if self._frame_counter % 300 == 0:
            for rule in self.rules:
                rule.prune(frame.frame_index, frame.video_timestamp_ms)
        events: List[ViolationEvent] = []
        for track in frame.tracks:
            for rule in self.rules:
                ev = rule.evaluate(track, frame, self.scene, self.timeline)
                if ev is not None:
                    # Enforce global idempotency
                    if ev.event_id not in self._emitted_event_ids:
                        self._emitted_event_ids.add(ev.event_id)
                        events.append(ev)
        return events

    def process_tracks_stream(self, frame_stream: Iterator[TrackFrame]) -> List[ViolationEvent]:
        all_events: List[ViolationEvent] = []
        for frame in frame_stream:
            evs = self.process_frame(frame)
            all_events.extend(evs)
        return all_events

    def process_tracks_file(self, tracks_jsonl_path: str | Path) -> List[ViolationEvent]:
        path = Path(tracks_jsonl_path)
        if not path.is_file():
            raise FileNotFoundError(f"tracks file not found: {path}")

        def _stream() -> Iterator[TrackFrame]:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        data = json.loads(line)
                        yield TrackFrame.from_dict(data)
                    except Exception:
                        continue

        return self.process_tracks_stream(_stream())

    @staticmethod
    def save_events_jsonl(events: List[ViolationEvent], output_path: str | Path) -> None:
        p = Path(output_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            for ev in events:
                f.write(json.dumps(ev.to_dict(), ensure_ascii=False) + "\n")
