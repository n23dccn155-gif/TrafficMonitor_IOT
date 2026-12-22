"""Rule: Vượt đèn đỏ (red_light).
Detects vehicles crossing the stop line when their road's signal group is RED.
"""
from __future__ import annotations

import math
from typing import Optional

from ..geometry import (
    bbox_center,
    bbox_iou,
    line_intersection_fraction,
    point_in_polygon,
    point_to_segment_distance,
    scale_bbox,
    scale_point,
    segment_intersection_fraction,
)
from ..schemas import SceneConfig, SignalTimeline, TrackFrame, TrackObservation, ViolationEvent, road_phase_for
from .base import BaseRule


class RedLightRule(BaseRule):
    def __init__(
        self,
        rule_run_id: str,
        max_gap_ms: int = 1500,
        min_penetration_px: float = 0.0,
        allow_opposite_lane_entry: bool = True,
        stop_line_margin_px: float = 18.0,
        min_center_displacement_px: float = 0.0,
        max_stationary_iou: Optional[float] = None,
        max_step_px: Optional[float] = None,
        require_same_road_destination: bool = False,
        accept_visual_tracked: bool = False,
        rearm_cooldown_ms: Optional[int] = None,
    ):
        super().__init__("red_light", rule_run_id, rearm_cooldown_ms=rearm_cooldown_ms)
        self.max_gap_ms = max_gap_ms
        self.min_penetration_px = float(min_penetration_px)
        self.allow_opposite_lane_entry = bool(allow_opposite_lane_entry)
        self.stop_line_margin_px = float(stop_line_margin_px)
        self.min_center_displacement_px = float(min_center_displacement_px)
        self.max_stationary_iou = max_stationary_iou
        self.max_step_px = max_step_px
        self.require_same_road_destination = bool(require_same_road_destination)
        self.accept_visual_tracked = bool(accept_visual_tracked)

    def _is_evaluable(self, observation: TrackObservation) -> bool:
        if observation.observation_kind == "detection":
            return True
        return bool(self.accept_visual_tracked and observation.visual_tracked and not observation.static_locked)

    def _has_genuine_body_motion(self, recent_bboxes, cur_bbox) -> bool:
        if self.min_center_displacement_px <= 0.0 and self.max_stationary_iou is None:
            return True
        if len(recent_bboxes) < 2:
            return False
        cur_ctr = bbox_center(cur_bbox)
        for _, old_bbox in recent_bboxes[:-1]:
            old_ctr = bbox_center(old_bbox)
            disp_ok = (
                self.min_center_displacement_px <= 0.0
                or math.hypot(cur_ctr[0] - old_ctr[0], cur_ctr[1] - old_ctr[1]) >= self.min_center_displacement_px
            )
            iou_ok = (
                self.max_stationary_iou is None
                or bbox_iou(old_bbox, cur_bbox) < self.max_stationary_iou
            )
            if disp_ok and iou_ok:
                return True
        return False

    def _emit_violation(
        self,
        observation: TrackObservation,
        frame: TrackFrame,
        scene: SceneConfig,
        timeline: SignalTimeline,
        bbox,
        stop_line_id: str,
        signal_group: str,
        phase: str,
        crossing_ms: int,
    ) -> ViolationEvent:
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
            f"Xe ID {observation.track_id} ({observation.vehicle_type}) cắt qua vạch dừng {stop_line_id} "
            f"của Tuyến {signal_group} khi tín hiệu đang {phase} tại mốc {crossing_ms}ms"
        )
        if timeline.mode == "web_signal_mp4":
            reason += " (ca thử theo đèn web)"
        return ViolationEvent(
            event_id=event_id,
            tracking_run_id=self.rule_run_id,
            rule_run_id=self.rule_run_id,
            segment_id=frame.segment_id,
            rule_type=self.rule_name,
            track_id=observation.track_id,
            vehicle_type=observation.vehicle_type,
            event_timestamp_ms=crossing_ms,
            bbox_xyxy=bbox,
            scene_config_version=scene.version,
            signal_source=timeline.mode,
            reason=reason,
        )

    def evaluate(
        self,
        observation: TrackObservation,
        frame: TrackFrame,
        scene: SceneConfig,
        timeline: Optional[SignalTimeline],
    ) -> Optional[ViolationEvent]:
        key = (frame.segment_id, observation.track_id)
        if not self._is_evaluable(observation):
            return None

        if not timeline:
            return None

        pt = scale_point(observation.ground_point_xy, frame.processing_size, scene.reference_size)
        bbox = scale_bbox(observation.bbox_xyxy, frame.processing_size, scene.reference_size)

        hist = self._track_history.setdefault(
            key,
            {
                "prev_pt": None,
                "prev_ms": None,
                "prev_signal_ms": None,
                "last_frame_index": frame.frame_index,
                "passed_on_permitted_phase": {},
                "pending_crossing": None,
                "recent_bboxes": [],
            },
        )

        prev_pt = hist["prev_pt"]
        prev_ms = hist["prev_ms"]
        prev_signal_ms = hist["prev_signal_ms"]
        hist["prev_pt"] = pt
        hist["prev_ms"] = frame.video_timestamp_ms
        hist["prev_signal_ms"] = frame.signal_time_ms
        hist["last_frame_index"] = frame.frame_index
        recent = hist["recent_bboxes"]
        cutoff_ms = frame.video_timestamp_ms - 2000
        if prev_ms is not None and frame.video_timestamp_ms < prev_ms:
            recent.clear()
        elif self.max_step_px is not None and prev_pt is not None and math.hypot(pt[0] - prev_pt[0], pt[1] - prev_pt[1]) > self.max_step_px:
            recent.clear()
        recent.append((frame.video_timestamp_ms, bbox))
        while len(recent) > 30 or (len(recent) > 1 and recent[0][0] < cutoff_ms):
            recent.pop(0)

        if self.is_locked(frame.segment_id, observation.track_id):
            if self.try_rearm(frame.segment_id, observation.track_id, frame.video_timestamp_ms, True):
                hist["pending_crossing"] = None
            else:
                return None

        # Clear permitted-pass flags if vehicle backed up significantly before the stop line or after 5s.
        permitted_map = hist["passed_on_permitted_phase"]
        for sl_id in list(permitted_map.keys()):
            info = permitted_map[sl_id]
            ex, ey = info["entry_dir"]
            cx, cy = info["cross_pt"]
            back_proj = (pt[0] - cx) * ex + (pt[1] - cy) * ey
            if back_proj <= -15.0 or (frame.video_timestamp_ms - info["at_ms"]) >= 5000:
                permitted_map.pop(sl_id, None)

        # Confirm or cancel an existing pending crossing (used to filter stationary bbox jitter).
        pending = hist.get("pending_crossing")
        if pending is not None:
            if frame.video_timestamp_ms - pending["crossing_ms"] > 2000 or frame.video_timestamp_ms < pending["crossing_ms"]:
                hist["pending_crossing"] = None
            else:
                ex, ey = pending["entry_dir"]
                cx, cy = pending["cross_pt"]
                if ex == 0.0 and ey == 0.0:
                    pen = math.hypot(pt[0] - cx, pt[1] - cy)
                else:
                    pen = (pt[0] - cx) * ex + (pt[1] - cy) * ey
                if pen < -2.0:
                    hist["pending_crossing"] = None
                elif (
                    pen >= self.min_penetration_px
                    and observation.track_quality == "confirmed"
                    and self._has_genuine_body_motion(recent, bbox)
                ):
                    hist["pending_crossing"] = None
                    return self._emit_violation(
                        observation=observation,
                        frame=frame,
                        scene=scene,
                        timeline=timeline,
                        bbox=bbox,
                        stop_line_id=pending["stop_line_id"],
                        signal_group=pending["road_signal_group"],
                        phase=pending["phase"],
                        crossing_ms=pending["crossing_ms"],
                    )

        # Seed prev_pt/prev_ms on tentative Frame 1 without triggering a violation yet.
        if observation.track_quality != "confirmed":
            return None

        if prev_pt is None:
            return None
        if prev_ms is not None:
            delta_ms = frame.video_timestamp_ms - prev_ms
            if delta_ms < 0 or delta_ms > self.max_gap_ms:
                # Backward or overly long gap: do not draw a straight line over the gap.
                return None

        move_dx = pt[0] - prev_pt[0]
        move_dy = pt[1] - prev_pt[1]
        move_mag = math.hypot(move_dx, move_dy)
        if move_mag < 1e-6:
            return None
        if self.max_step_px is not None and move_mag > self.max_step_px:
            hist["pending_crossing"] = None
            return None

        # Check each road's stop lines (supports 2 or more points polyline)
        for road_key, road in scene.roads.items():
            for stop_line in road.stop_lines:
                if len(stop_line.line) < 2:
                    continue
                if stop_line.id in permitted_map:
                    continue

                region = next((r for r in road.direction_regions if r.id == stop_line.direction_region_id), None)
                if not region:
                    continue

                entry_dir = None
                if region.allowed_direction:
                    amag = math.hypot(region.allowed_direction[0], region.allowed_direction[1])
                    if amag >= 1e-6:
                        entry_dir = (
                            region.allowed_direction[0] / amag,
                            region.allowed_direction[1] / amag,
                        )

                crossing_fraction = None
                # Path A: exact crossing inside the stop line's own direction region.
                if point_in_polygon(prev_pt, region.polygon):
                    if entry_dir is None or (move_dx * entry_dir[0] + move_dy * entry_dir[1]) > 0.0:
                        for i in range(len(stop_line.line) - 1):
                            s1, s2 = stop_line.line[i], stop_line.line[i + 1]
                            fraction = segment_intersection_fraction(prev_pt, pt, s1, s2)
                            if fraction is not None and 0.0 <= fraction < 1.0:
                                crossing_fraction = fraction
                                break

                # Path B: extended full-road entry + edge margin (catches wrong-way or curb-hugging vehicles).
                if crossing_fraction is None and self.allow_opposite_lane_entry and entry_dir is not None:
                    cos_angle = (move_dx * entry_dir[0] + move_dy * entry_dir[1]) / move_mag
                    if cos_angle >= 0.5:
                        prev_in_road = any(point_in_polygon(prev_pt, r.polygon) for r in road.direction_regions)
                        min_prev_dist = min(
                            point_to_segment_distance(prev_pt, stop_line.line[i], stop_line.line[i + 1])
                            for i in range(len(stop_line.line) - 1)
                        )
                        if prev_in_road or min_prev_dist <= self.stop_line_margin_px:
                            dest_ok = True
                            if self.require_same_road_destination:
                                dest_in_inter = bool(scene.intersection_polygon and point_in_polygon(pt, scene.intersection_polygon))
                                dest_in_road = any(point_in_polygon(pt, r.polygon) for r in road.direction_regions)
                                dest_near_line = min(
                                    point_to_segment_distance(pt, stop_line.line[j], stop_line.line[j + 1])
                                    for j in range(len(stop_line.line) - 1)
                                ) <= 2.0 * self.stop_line_margin_px
                                dest_ok = dest_in_inter or dest_in_road or dest_near_line
                            if dest_ok:
                                for i in range(len(stop_line.line) - 1):
                                    s1, s2 = stop_line.line[i], stop_line.line[i + 1]
                                    hit = line_intersection_fraction(prev_pt, pt, s1, s2)
                                    if hit is not None and 0.0 <= hit[0] < 1.0:
                                        t_frac, u_frac = hit
                                        cand_cross = [prev_pt[0] + t_frac * move_dx, prev_pt[1] + t_frac * move_dy]
                                        if (
                                            0.0 <= u_frac <= 1.0
                                            or any(point_in_polygon(cand_cross, r.polygon) for r in road.direction_regions)
                                            or point_to_segment_distance(cand_cross, s1, s2) <= self.stop_line_margin_px
                                        ):
                                            crossing_fraction = t_frac
                                            break

                if crossing_fraction is not None:
                    cross_pt = [
                        prev_pt[0] + crossing_fraction * move_dx,
                        prev_pt[1] + crossing_fraction * move_dy,
                    ]
                    crossing_ms = round(prev_ms + crossing_fraction * (frame.video_timestamp_ms - prev_ms))
                    signal_crossing_ms = round(
                        prev_signal_ms + crossing_fraction * (frame.signal_time_ms - prev_signal_ms)
                    )
                    current_phase = timeline.get_phase_at(signal_crossing_ms)

                    if current_phase == "UNKNOWN":
                        # Insufficient evidence due to missing signal log; keep checking
                        # the remaining stop lines in this same frame.
                        continue

                    # Yellow is a separate phase; crossing on one's own yellow
                    # must not be reported as a red-light violation.
                    # ALL_YELLOW means manual flashing yellow (both may pass);
                    # composite auto phases check each road's own signal color.
                    if current_phase == "ALL_YELLOW" or road_phase_for(current_phase, road.signal_group) in {"GREEN", "YELLOW"}:
                        permitted_map[stop_line.id] = {
                            "at_ms": crossing_ms,
                            "cross_pt": cross_pt,
                            "entry_dir": entry_dir or (0.0, 0.0),
                        }
                        continue
                    else:
                        if entry_dir is not None:
                            penetration = (pt[0] - cross_pt[0]) * entry_dir[0] + (pt[1] - cross_pt[1]) * entry_dir[1]
                            step_forward = move_dx * entry_dir[0] + move_dy * entry_dir[1]
                        else:
                            penetration = math.hypot(pt[0] - cross_pt[0], pt[1] - cross_pt[1])
                            step_forward = move_mag

                        if (
                            self._has_genuine_body_motion(recent, bbox)
                            and (
                                self.min_penetration_px <= 0.0
                                or penetration >= self.min_penetration_px
                                or (penetration > 2.0 and step_forward >= self.min_penetration_px * 1.5)
                            )
                        ):
                            hist["pending_crossing"] = None
                            return self._emit_violation(
                                observation=observation,
                                frame=frame,
                                scene=scene,
                                timeline=timeline,
                                bbox=bbox,
                                stop_line_id=stop_line.id,
                                signal_group=road.signal_group,
                                phase=current_phase,
                                crossing_ms=crossing_ms,
                            )

                        hist["pending_crossing"] = {
                            "stop_line_id": stop_line.id,
                            "road_signal_group": road.signal_group,
                            "crossing_ms": crossing_ms,
                            "phase": current_phase,
                            "cross_pt": cross_pt,
                            "entry_dir": entry_dir or (0.0, 0.0),
                        }
                        return None

        return None
