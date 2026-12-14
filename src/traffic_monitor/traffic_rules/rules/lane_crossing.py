"""Rule: Lấn qua vạch phân cách hai chiều (lane_encroachment).
Detects vehicles encroaching across the center_boundary between two opposing direction regions.
"""
from __future__ import annotations

import math
from typing import Optional

from ..geometry import (
    bbox_center, bbox_iou, point_in_polygon, point_to_segment_distance,
    scale_bbox, scale_point, segment_intersection_fraction,
)
from ..schemas import SceneConfig, SignalTimeline, TrackFrame, TrackObservation, ViolationEvent
from .base import BaseRule, RuleState


class LaneEncroachmentRule(BaseRule):
    def __init__(
        self,
        rule_run_id: str,
        buffer_distance_px: float = 8.0,
        min_consecutive_frames: int = 3,
        max_frame_gap: int = 1,
        max_gap_ms: Optional[int] = None,
        center_fallback: bool = False,
        min_center_displacement_px: float = 0.0,
        max_stationary_iou: Optional[float] = None,
        max_step_px: Optional[float] = None,
        use_bbox_center: bool = False,
        instant_crossing_buffer_px: Optional[float] = None,
        accept_visual_tracked: bool = False,
        rearm_cooldown_ms: Optional[int] = None,
    ):
        super().__init__("lane_encroachment", rule_run_id, rearm_cooldown_ms=rearm_cooldown_ms)
        self.buffer_distance_px = buffer_distance_px
        self.min_consecutive_frames = min_consecutive_frames
        self.max_frame_gap = max(1, int(max_frame_gap))
        self.max_gap_ms = max_gap_ms
        self.center_fallback = bool(center_fallback)
        self.min_center_displacement_px = float(min_center_displacement_px)
        self.max_stationary_iou = max_stationary_iou
        self.max_step_px = max_step_px
        self.use_bbox_center = bool(use_bbox_center)
        self.instant_crossing_buffer_px = instant_crossing_buffer_px
        self.accept_visual_tracked = bool(accept_visual_tracked)

    def _is_evaluable(self, observation: TrackObservation) -> bool:
        if observation.observation_kind == "detection":
            return True
        return bool(self.accept_visual_tracked and observation.visual_tracked and not observation.static_locked)

    def _eval_point(self, pt, bbox):
        if self.use_bbox_center and bbox and len(bbox) >= 4:
            cx, cy = bbox_center(bbox)
            return [round(cx), round(cy)]
        return pt

    @staticmethod
    def _match_region(pt, bbox, scene: SceneConfig, center_fallback: bool):
        for r_key, road in scene.roads.items():
            for region in road.direction_regions:
                if point_in_polygon(pt, region.polygon):
                    return r_key, region
        if center_fallback:
            ctr = [(bbox[0] + bbox[2]) // 2, (bbox[1] + bbox[3]) // 2]
            for r_key, road in scene.roads.items():
                for region in road.direction_regions:
                    if point_in_polygon(ctr, region.polygon):
                        return r_key, region
        return None, None

    def evaluate(
        self,
        observation: TrackObservation,
        frame: TrackFrame,
        scene: SceneConfig,
        timeline: Optional[SignalTimeline],
    ) -> Optional[ViolationEvent]:
        key = (frame.segment_id, observation.track_id)
        if self.is_locked(frame.segment_id, observation.track_id):
            if self.rearm_cooldown_ms is None or not self._is_evaluable(observation):
                return None
            raw_pt = scale_point(observation.ground_point_xy, frame.processing_size, scene.reference_size)
            bbox = scale_bbox(observation.bbox_xyxy, frame.processing_size, scene.reference_size)
            pt = self._eval_point(raw_pt, bbox)
            hist = self._track_history.get(key)
            if scene.intersection_polygon and point_in_polygon(pt, scene.intersection_polygon):
                compliant = True
            else:
                r_key, reg = self._match_region(pt, bbox, scene, self.center_fallback)
                if reg is None or hist is None or r_key != hist.get("road_key") or reg.id == hist.get("origin_region_id"):
                    compliant = True
                else:
                    compliant = False
            if self.try_rearm(frame.segment_id, observation.track_id, frame.video_timestamp_ms, compliant):
                self._track_history.pop(key, None)
            return None

        if not self._is_evaluable(observation):
            return None

        raw_pt = scale_point(observation.ground_point_xy, frame.processing_size, scene.reference_size)
        bbox = scale_bbox(observation.bbox_xyxy, frame.processing_size, scene.reference_size)
        pt = self._eval_point(raw_pt, bbox)

        # Ignore if vehicle is in the intersection zone
        if scene.intersection_polygon and point_in_polygon(pt, scene.intersection_polygon):
            self._track_history.pop(key, None)
            return None

        # Find which region the point is currently in
        current_road_key, current_region = self._match_region(pt, bbox, scene, self.center_fallback)

        if current_region is None:
            self._track_history.pop(key, None)
            return None

        hist = self._track_history.get(key)
        if hist is not None:
            if self.max_gap_ms is not None:
                prev_ms = hist.get("last_ms", frame.video_timestamp_ms)
                delta_ms = frame.video_timestamp_ms - prev_ms
                if frame.frame_index < hist["last_frame_index"] or not (0 <= delta_ms <= self.max_gap_ms):
                    self._track_history.pop(key, None)
                    hist = None
            elif not (1 <= frame.frame_index - hist["last_frame_index"] <= self.max_frame_gap):
                self._track_history.pop(key, None)
                hist = None
        if hist is not None and self.max_step_px is not None:
            prev_pt = hist.get("prev_pt")
            if prev_pt is not None and math.hypot(pt[0] - prev_pt[0], pt[1] - prev_pt[1]) > self.max_step_px:
                self._track_history.pop(key, None)
                hist = None
        if hist is None or hist["road_key"] != current_road_key:
            self._track_history[key] = {
                "origin_region_id": current_region.id,
                "origin_bbox": bbox,
                "origin_center": bbox_center(bbox),
                "prev_pt": pt,
                "road_key": current_road_key,
                "consecutive_violation_count": 0,
                "first_violation_ms": frame.video_timestamp_ms,
                "first_bbox": bbox,
                "last_frame_index": frame.frame_index,
                "last_ms": frame.video_timestamp_ms,
            }
            return None

        prev_eval_pt = hist.get("prev_pt")
        hist["last_frame_index"] = frame.frame_index
        hist["last_ms"] = frame.video_timestamp_ms
        hist["prev_pt"] = pt

        # Seed origin_region_id on tentative Frame 1 without counting or emitting.
        if observation.track_quality != "confirmed":
            return None

        if current_region.id == hist["origin_region_id"]:
            hist["consecutive_violation_count"] = 0
            return None

        if self.min_center_displacement_px > 0.0 or self.max_stationary_iou is not None:
            origin_ctr = hist["origin_center"]
            cur_ctr = bbox_center(bbox)
            if self.min_center_displacement_px > 0.0 and math.hypot(cur_ctr[0] - origin_ctr[0], cur_ctr[1] - origin_ctr[1]) < self.min_center_displacement_px:
                hist["consecutive_violation_count"] = 0
                return None
            if self.max_stationary_iou is not None and bbox_iou(hist["origin_bbox"], bbox) >= self.max_stationary_iou:
                hist["consecutive_violation_count"] = 0
                return None

        road = scene.roads[current_road_key]
        if not road.center_boundary or len(road.center_boundary) < 2:
            return None

        dist_to_boundary = min(
            point_to_segment_distance(pt, road.center_boundary[i], road.center_boundary[i + 1])
            for i in range(len(road.center_boundary) - 1)
        )

        if dist_to_boundary >= self.buffer_distance_px:
            hist["consecutive_violation_count"] += 1
            if hist["consecutive_violation_count"] == 1:
                hist["first_violation_ms"] = frame.video_timestamp_ms
                hist["first_bbox"] = bbox

            crossed_boundary = bool(
                prev_eval_pt is not None
                and any(
                    segment_intersection_fraction(prev_eval_pt, pt, road.center_boundary[i], road.center_boundary[i + 1]) is not None
                    for i in range(len(road.center_boundary) - 1)
                )
            )
            fast_confirmed = (
                self.instant_crossing_buffer_px is not None
                and (crossed_boundary or dist_to_boundary >= self.instant_crossing_buffer_px)
            )
            if hist["consecutive_violation_count"] >= self.min_consecutive_frames or fast_confirmed:
                occurrence = self.lock_track(
                    frame.segment_id, observation.track_id, at_ms=frame.video_timestamp_ms
                )
                event_id = ViolationEvent.generate_id(
                    self.rule_run_id,
                    frame.segment_id,
                    observation.track_id,
                    self.rule_name,
                    occurrence=occurrence,
                )
                reason = (
                    f"Xe ID {observation.track_id} ({observation.vehicle_type}) lấn qua vạch phân cách giữa hai chiều "
                    f"của {road.name} (từ vùng {hist['origin_region_id']} sang vùng đối diện, khoảng cách {dist_to_boundary:.1f}px)"
                )
                return ViolationEvent(
                    event_id=event_id,
                    tracking_run_id=self.rule_run_id,
                    rule_run_id=self.rule_run_id,
                    segment_id=frame.segment_id,
                    rule_type=self.rule_name,
                    track_id=observation.track_id,
                    vehicle_type=observation.vehicle_type,
                    event_timestamp_ms=hist["first_violation_ms"],
                    bbox_xyxy=hist["first_bbox"],
                    scene_config_version=scene.version,
                    signal_source=timeline.mode if timeline else "none",
                    reason=reason,
                )
        else:
            hist["consecutive_violation_count"] = 0

        return None
