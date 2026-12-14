"""Rule: Đi ngược chiều (wrong_way).
Detects vehicles driving against the configured direction_region allowed_direction.
"""
from __future__ import annotations

import math
from typing import Optional

from ..geometry import (
    bbox_center, bbox_iou, point_in_polygon, point_to_segment_distance,
    scale_bbox, scale_point, vector_angle_degrees,
)
from ..schemas import SceneConfig, SignalTimeline, TrackFrame, TrackObservation, ViolationEvent
from .base import BaseRule


class WrongWayRule(BaseRule):
    def __init__(
        self,
        rule_run_id: str,
        min_displacement_px: float = 20.0,
        min_consecutive_frames: int = 3,
        angle_threshold_deg: float = 120.0,
        max_frame_gap: int = 1,
        max_gap_ms: Optional[int] = None,
        forward_jitter_px: float = 4.0,
        max_history_points: int = 20,
        center_fallback: bool = False,
        region_hysteresis_px: float = 0.0,
        min_center_displacement_px: float = 0.0,
        max_stationary_iou: Optional[float] = None,
        max_step_px: Optional[float] = None,
        instant_displacement_px: Optional[float] = None,
        instant_angle_threshold_deg: float = 125.0,
        preserve_transition_anchor: bool = False,
        use_bbox_center: bool = False,
        accept_visual_tracked: bool = False,
        rearm_cooldown_ms: Optional[int] = None,
    ):
        super().__init__("wrong_way", rule_run_id, rearm_cooldown_ms=rearm_cooldown_ms)
        self.min_displacement_px = min_displacement_px
        self.min_consecutive_frames = min_consecutive_frames
        self.angle_threshold_deg = angle_threshold_deg
        self.max_frame_gap = max(1, int(max_frame_gap))
        self.max_gap_ms = max_gap_ms
        self.forward_jitter_px = float(forward_jitter_px)
        self.max_history_points = max(2, int(max_history_points))
        self.center_fallback = bool(center_fallback)
        self.region_hysteresis_px = float(region_hysteresis_px)
        self.min_center_displacement_px = float(min_center_displacement_px)
        self.max_stationary_iou = max_stationary_iou
        self.max_step_px = max_step_px
        self.instant_displacement_px = instant_displacement_px
        self.instant_angle_threshold_deg = float(instant_angle_threshold_deg)
        self.preserve_transition_anchor = bool(preserve_transition_anchor)
        self.use_bbox_center = bool(use_bbox_center)
        self.accept_visual_tracked = bool(accept_visual_tracked)
        self._last_seen_point: dict = {}

    def reset(self) -> None:
        super().reset()
        self._last_seen_point.clear()

    def prune(self, current_frame_index: int, current_ms: int, max_idle_frames: int = 600, max_idle_ms: int = 60_000) -> int:
        removed = super().prune(current_frame_index, current_ms, max_idle_frames=max_idle_frames, max_idle_ms=max_idle_ms)
        stale = [k for k, info in self._last_seen_point.items() if current_ms - info[2] > max_idle_ms]
        for k in stale:
            self._last_seen_point.pop(k, None)
        return removed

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
    def _find_region(pt, bbox, scene: SceneConfig, center_fallback: bool):
        for road in scene.roads.values():
            for region in road.direction_regions:
                if point_in_polygon(pt, region.polygon):
                    return road, region
        if center_fallback:
            ctr = [(bbox[0] + bbox[2]) // 2, (bbox[1] + bbox[3]) // 2]
            for road in scene.roads.values():
                for region in road.direction_regions:
                    if point_in_polygon(ctr, region.polygon):
                        return road, region
        return None, None

    def _match_region(self, pt, bbox, scene: SceneConfig, prev_region_id: Optional[str] = None):
        road, region = self._find_region(pt, bbox, scene, self.center_fallback)
        if region is None:
            return None, None
        if prev_region_id and region.id != prev_region_id and self.region_hysteresis_px > 0.0:
            prev_region = next((r for r in road.direction_regions if r.id == prev_region_id), None)
            if prev_region is not None and road.center_boundary and len(road.center_boundary) >= 2:
                dist_to_center = min(
                    point_to_segment_distance(pt, road.center_boundary[i], road.center_boundary[i + 1])
                    for i in range(len(road.center_boundary) - 1)
                )
                if dist_to_center < self.region_hysteresis_px:
                    return road, prev_region
        return road, region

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
            self._last_seen_point[key] = (pt, bbox, frame.video_timestamp_ms)
            hist = self._track_history.get(key)
            if scene.intersection_polygon and point_in_polygon(pt, scene.intersection_polygon):
                compliant = True
                if hist is not None:
                    hist["locked_last_pt"] = None
            else:
                prev_reg_id = hist.get("region_id") if hist else None
                _, matched_region = self._match_region(pt, bbox, scene, prev_region_id=prev_reg_id)
                if matched_region is None:
                    compliant = True
                    if hist is not None:
                        hist["locked_last_pt"] = None
                else:
                    allowed_mag = math.hypot(matched_region.allowed_direction[0], matched_region.allowed_direction[1])
                    last_pt = hist.get("locked_last_pt") if hist else None
                    if hist is not None and hist.get("region_id") == matched_region.id and last_pt is not None and allowed_mag >= 1e-6:
                        ax = matched_region.allowed_direction[0] / allowed_mag
                        ay = matched_region.allowed_direction[1] / allowed_mag
                        step_proj = (pt[0] - last_pt[0]) * ax + (pt[1] - last_pt[1]) * ay
                        compliant = step_proj > self.forward_jitter_px
                    else:
                        compliant = False
                    if hist is not None:
                        hist["region_id"] = matched_region.id
                        hist["locked_last_pt"] = pt
            if self.try_rearm(frame.segment_id, observation.track_id, frame.video_timestamp_ms, compliant):
                self._track_history.pop(key, None)
            return None

        # Only use real detections (or moving visual_tracked frames when enabled)
        if not self._is_evaluable(observation):
            return None

        # Scale ground point and bbox to scene reference size
        raw_pt = scale_point(observation.ground_point_xy, frame.processing_size, scene.reference_size)
        bbox = scale_bbox(observation.bbox_xyxy, frame.processing_size, scene.reference_size)
        pt = self._eval_point(raw_pt, bbox)
        prev_seen = self._last_seen_point.get(key)
        self._last_seen_point[key] = (pt, bbox, frame.video_timestamp_ms)

        # Ignore if vehicle is currently inside the central intersection area
        if scene.intersection_polygon and point_in_polygon(pt, scene.intersection_polygon):
            self._track_history.pop(key, None)
            return None

        prev_region_id = self._track_history.get(key, {}).get("region_id")
        _, matched_region = self._match_region(pt, bbox, scene, prev_region_id=prev_region_id)

        if not matched_region:
            self._track_history.pop(key, None)
            return None

        prev_hist = self._track_history.get(key)
        if prev_hist is not None:
            if prev_hist.get("region_id") != matched_region.id:
                self._track_history.pop(key, None)
            elif self.max_step_px is not None and prev_hist.get("points"):
                last_pt = prev_hist["points"][-1]
                if math.hypot(pt[0] - last_pt[0], pt[1] - last_pt[1]) > self.max_step_px:
                    self._track_history.pop(key, None)
            if key in self._track_history:
                if self.max_gap_ms is not None:
                    prev_ms = prev_hist.get("last_ms", frame.video_timestamp_ms)
                    delta_ms = frame.video_timestamp_ms - prev_ms
                    if frame.frame_index < prev_hist.get("last_frame_index", frame.frame_index) or not (0 <= delta_ms <= self.max_gap_ms):
                        self._track_history.pop(key, None)
                else:
                    delta_frames = frame.frame_index - prev_hist.get("last_frame_index", frame.frame_index - 1)
                    if not (1 <= delta_frames <= self.max_frame_gap):
                        # A missing detection gap beyond max_frame_gap breaks a consecutive confirmation sequence.
                        self._track_history.pop(key, None)

        # Maintain track history (preserving transition anchor from intersection/adjacent lane when enabled)
        is_new_hist = key not in self._track_history
        hist = self._track_history.setdefault(
            key,
            {
                "region_id": matched_region.id,
                "points": [],
                "first_violation_ms": frame.video_timestamp_ms,
                "first_bbox": bbox,
                "consecutive_violation_count": 0,
                "last_frame_index": frame.frame_index,
                "last_ms": frame.video_timestamp_ms,
            },
        )
        if is_new_hist and self.preserve_transition_anchor and prev_seen is not None:
            p_pt, p_bbox, p_ms = prev_seen
            dt_prev = frame.video_timestamp_ms - p_ms
            step_prev = math.hypot(pt[0] - p_pt[0], pt[1] - p_pt[1])
            max_gap = self.max_gap_ms if self.max_gap_ms is not None else 2000
            if 0 <= dt_prev <= max_gap and (self.max_step_px is None or step_prev <= self.max_step_px):
                hist["points"].append((p_pt[0], p_pt[1], p_ms, p_bbox))
        hist["last_frame_index"] = frame.frame_index
        hist["last_ms"] = frame.video_timestamp_ms
        hist["points"].append((pt[0], pt[1], frame.video_timestamp_ms, bbox))
        if len(hist["points"]) > self.max_history_points:
            hist["points"].pop(0)

        # Seed history on tentative Frame 1 without evaluating or emitting violations.
        if observation.track_quality != "confirmed":
            return None

        # Need at least 2 distinct points separated by time
        if len(hist["points"]) < 2:
            return None

        allowed_mag = math.hypot(matched_region.allowed_direction[0], matched_region.allowed_direction[1])
        if allowed_mag < 1e-6:
            return None
        ax = matched_region.allowed_direction[0] / allowed_mag
        ay = matched_region.allowed_direction[1] / allowed_mag

        # Anchor at the furthest forward point along allowed_direction in the recent window
        # so a U-turn inside the same region is evaluated from its apex instead of entry point.
        anchor_pt = max(hist["points"], key=lambda p: p[0] * ax + p[1] * ay)
        dx = pt[0] - anchor_pt[0]
        dy = pt[1] - anchor_pt[1]
        dist = math.hypot(dx, dy)

        prev_pt = hist["points"][-2]
        step_proj = (pt[0] - prev_pt[0]) * ax + (pt[1] - prev_pt[1]) * ay

        if step_proj > self.forward_jitter_px:
            hist["consecutive_violation_count"] = 0
            return None

        if dist < self.min_displacement_px:
            hist["consecutive_violation_count"] = 0
            return None

        if step_proj > 0.0:
            # Tiny 1-4px bbox edge jitter forward: pause without erasing prior confirmation.
            return None

        anchor_bbox = anchor_pt[3] if len(anchor_pt) > 3 else None
        if anchor_bbox is not None and (self.min_center_displacement_px > 0.0 or self.max_stationary_iou is not None):
            anchor_ctr = bbox_center(anchor_bbox)
            cur_ctr = bbox_center(bbox)
            if self.min_center_displacement_px > 0.0 and math.hypot(cur_ctr[0] - anchor_ctr[0], cur_ctr[1] - anchor_ctr[1]) < self.min_center_displacement_px:
                hist["consecutive_violation_count"] = 0
                return None
            if self.max_stationary_iou is not None and bbox_iou(anchor_bbox, bbox) >= self.max_stationary_iou:
                hist["consecutive_violation_count"] = 0
                return None

        # Compare movement vector with allowed direction
        angle = vector_angle_degrees((dx, dy), matched_region.allowed_direction)

        if angle >= self.angle_threshold_deg:
            hist["consecutive_violation_count"] += 1
            if hist["consecutive_violation_count"] == 1:
                hist["first_violation_ms"] = frame.video_timestamp_ms
                hist["first_bbox"] = bbox

            fast_confirmed = (
                self.instant_displacement_px is not None
                and dist >= self.instant_displacement_px
                and angle >= self.instant_angle_threshold_deg
                and step_proj <= -4.0
            )
            if hist["consecutive_violation_count"] >= self.min_consecutive_frames or fast_confirmed:
                # Trigger confirmed violation once and lock!
                hist["locked_last_pt"] = pt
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
                    f"Xe ID {observation.track_id} ({observation.vehicle_type}) di chuyển ngược chiều tại {matched_region.name} "
                    f"(lệch {angle:.1f}°, quãng đường {dist:.1f}px trong {hist['consecutive_violation_count']} frames)"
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
