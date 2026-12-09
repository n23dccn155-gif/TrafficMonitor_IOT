"""Bộ ổn định track ID dùng chung cho Web Live và CLI MP4 (không phụ thuộc Django).

ByteTrack hay đổi ID khi xe bị che, đi nhanh hơn số frame xử lý được, hoặc khi
độ tin cậy tụt một vài frame. Module này gom toàn bộ box của một frame và ghép lại
theo 3 vòng:

- Pass 1: giữ các ``raw_id`` đang hoạt động (chống cướp ID trong cùng frame) và
  chặn trường hợp ByteTrack tái sử dụng một ``raw_id`` cũ cho xe khác (teleport).
- Pass 2: ghép tối ưu toàn cục (Hungarian) giữa ``raw_id`` mới và các track vừa
  mất, dùng cả vị trí dự đoán, vị trí cuối, IoU, tỉ lệ diện tích và histogram HSV+V.
- Pass 3: nối tạm box ``raw_id is None`` (rớt ``conf``) vào track đã xác nhận vừa
  mất trong thời gian rất ngắn; box không khớp vẫn là untracked.

Nhờ vậy ID ổn định được giữ qua các lần ByteTrack đổi ID, kể cả khi FPS thấp.
"""
from __future__ import annotations

import math
from collections import Counter, deque

import cv2
import numpy as np
from scipy.optimize import linear_sum_assignment

from src.traffic_monitor.traffic_rules.geometry import point_in_polygon

MIN_TRACK_FRAMES = 3        # track phải xuất hiện ít nhất N frame mới được xét luật
SMOOTH_POINTS = 3           # số điểm chân dùng để tính trung bình trượt
LIVE_SMOOTH_ALPHA = 0.78    # EMA nhanh cho live: lọc rung nhẹ nhưng không trễ cắt vạch
NEW_TRACK_CONF = 0.20       # ngưỡng tối thiểu để detection mới tự khởi tạo track trực tiếp
TRAJECTORY_POINTS = 60
FORGET_AFTER_FRAMES = 300   # quên track đã mất quá lâu để bộ nhớ không tăng mãi
STITCH_MAX_GAP_MS = 3000    # track mất lâu hơn mức này thì không nối ID nữa
BRIDGE_MAX_GAP_MS = 800     # cửa sổ nối box rớt conf (raw_id is None)
COAST_MOVING_MS = 1200      # giữ nhãn hiển thị khi xe đang chạy bị rớt frame
COAST_STATIC_MS = 2000      # giữ nhãn hiển thị khi xe đứng yên (chờ đèn đỏ) bị rớt frame
COAST_STATIC_SPEED = 0.03   # px/ms (~30 px/s) -> coi là xe đứng yên
COAST_VELOCITY_DECAY = 0.65 # giảm chấn vận tốc mỗi frame rớt để box không trôi xa
STICKY_CLASS_MIN_AGE = 3    # chốt nhãn loại xe sau N lần thấy để không nhấp nháy car/truck
STITCH_MIN_PX = 45.0        # bán kính nối ID tối thiểu quanh vị trí dự đoán
MIN_VELOCITY_DT_MS = 25     # bỏ qua chênh lệch thời gian quá nhỏ (jitter timestamp)
VELOCITY_EMA_ALPHA = 0.4    # làm mượt vận tốc để box giật không kéo điểm dự đoán
MAX_VELOCITY_PX_PER_MS = 2.0  # kẹp biên vận tốc (px/ms), tránh nhảy cóc phi thực tế

TELEPORT_MIN_PX = 120.0     # ID cũ nhảy xa hơn mức này bị coi là đã đổi chủ
TELEPORT_DIAG_FACTOR = 3.0
TELEPORT_SPEED_FACTOR = 0.6
TELEPORT_MAX_GAP_MS = 1000  # phần vận tốc chỉ tính tối đa 1 giây
TELEPORT_APPEARANCE_DIST = 0.65
TELEPORT_IOU = 0.35

APPEARANCE_INNER_RATIO = 0.6   # chỉ lấy 60% lõi box, bỏ viền chứa mặt đường
APPEARANCE_MAX_SIDE = 32
APPEARANCE_BINS_HS = (12, 4)   # histogram 2D H x S
APPEARANCE_BINS_V = 8          # histogram 1D V cho xe đen/trắng/bạc
APPEARANCE_WEIGHT_HS = 0.6
APPEARANCE_WEIGHT_V = 0.4
APPEARANCE_EMA_ALPHA = 0.2

MAX_AREA_RATIO = 2.8           # box đổi diện tích quá nhiều là xe khác
MAX_APPEARANCE_DIST = 0.50
IOU_BYPASS_APPEARANCE = 0.40   # box trùng khít thì bỏ qua kiểm tra màu
BRIDGE_MAX_AREA_RATIO = 2.2
BRIDGE_MAX_APPEARANCE_DIST = 0.35
BRIDGE_MIN_IOU = 0.30

_INFEASIBLE = 1e6


def _bbox_area(bbox) -> float:
    if bbox is None:
        return 0.0
    return max(0.0, float(bbox[2]) - float(bbox[0])) * max(0.0, float(bbox[3]) - float(bbox[1]))


def _bbox_diag(bbox) -> float:
    if bbox is None:
        return 0.0
    return math.hypot(float(bbox[2]) - float(bbox[0]), float(bbox[3]) - float(bbox[1]))


def _box_iou(a, b) -> float:
    if a is None or b is None:
        return 0.0
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    union = _bbox_area(a) + _bbox_area(b) - inter
    return inter / union if union > 0 else 0.0


def _area_ratio(a, b) -> float | None:
    area_a, area_b = _bbox_area(a), _bbox_area(b)
    if area_a <= 0 or area_b <= 0:
        return None
    return max(area_a / area_b, area_b / area_a)


def _appearance_distance(a, b) -> float:
    """Khoảng cách cosine giữa hai histogram đã chuẩn hóa L2 (0 = giống hệt)."""
    return float(np.clip(1.0 - float(np.dot(a, b)), 0.0, 1.0))


class TrackFilter:
    """Giữ trạng thái từng track để quyết định track nào đủ tin cậy cho Rule Engine.

    ``update_frame`` là API chính: nhận toàn bộ box của một frame và trả về danh
    sách trạng thái tương ứng. ``update`` giữ lại cho code cũ chạy từng box một.
    """

    def __init__(self, min_frames: int = MIN_TRACK_FRAMES, smooth_points: int = SMOOTH_POINTS,
                 stitch_max_gap_ms: int = STITCH_MAX_GAP_MS,
                 smooth_alpha: float | None = None,
                 coast_moving_ms: int = COAST_MOVING_MS,
                 coast_static_ms: int = COAST_STATIC_MS,
                 new_track_conf: float = NEW_TRACK_CONF):
        self.min_frames = min_frames
        self.smooth_points = max(1, smooth_points)
        self.stitch_max_gap_ms = stitch_max_gap_ms
        self.smooth_alpha = smooth_alpha
        self.coast_moving_ms = coast_moving_ms
        self.coast_static_ms = coast_static_ms
        self.new_track_conf = new_track_conf
        self._frame = 0
        self._tracks: dict[int, dict] = {}   # ID ổn định -> trạng thái
        self._alias: dict[int, int] = {}     # ID của ByteTrack -> ID ổn định
        self._spare_id = 1_000_000           # ID riêng khi ID của ByteTrack đã thuộc xe khác
        self._next_direct_id = 1

    def clear(self):
        self._tracks.clear()
        self._alias.clear()
        self._next_direct_id = 1

    def next_frame(self):
        """Gọi mỗi frame; quên các track đã mất lâu để bộ nhớ không tăng mãi."""
        self._frame += 1
        stale = {
            tid for tid, track in self._tracks.items()
            if self._frame - track["last_seen"] > FORGET_AFTER_FRAMES
        }
        for tid in stale:
            del self._tracks[tid]
        self._alias = {raw: tid for raw, tid in self._alias.items() if tid not in stale}

    # ------------------------------------------------------------------ ngoại hình
    def _extract_appearance(self, frame, bbox) -> np.ndarray | None:
        """Vector 56 chiều (H x S 12x4 + V 8) của phần lõi box, chuẩn hóa L2."""
        if frame is None or bbox is None:
            return None
        frame_h, frame_w = frame.shape[:2]
        x1, y1, x2, y2 = (int(round(float(v))) for v in bbox[:4])
        x1, x2 = max(0, min(x1, frame_w)), max(0, min(x2, frame_w))
        y1, y2 = max(0, min(y1, frame_h)), max(0, min(y2, frame_h))
        box_w, box_h = x2 - x1, y2 - y1
        if box_w < 4 or box_h < 4:
            return None
        center_x, center_y = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        inner_w, inner_h = box_w * APPEARANCE_INNER_RATIO, box_h * APPEARANCE_INNER_RATIO
        ix1, iy1 = int(round(center_x - inner_w / 2)), int(round(center_y - inner_h / 2))
        ix2, iy2 = int(round(center_x + inner_w / 2)), int(round(center_y + inner_h / 2))
        crop = frame[iy1:iy2, ix1:ix2]
        if crop.size == 0:
            return None
        hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
        longest = max(hsv.shape[:2])
        if longest > APPEARANCE_MAX_SIDE:
            scale = APPEARANCE_MAX_SIDE / longest
            hsv = cv2.resize(
                hsv,
                (max(1, round(hsv.shape[1] * scale)), max(1, round(hsv.shape[0] * scale))),
                interpolation=cv2.INTER_AREA,
            )
        hue, sat, val = hsv[..., 0], hsv[..., 1], hsv[..., 2]
        hs_hist, _, _ = np.histogram2d(
            hue.ravel(), sat.ravel(), bins=APPEARANCE_BINS_HS, range=[[0, 180], [0, 256]],
        )
        v_hist, _ = np.histogram(val.ravel(), bins=APPEARANCE_BINS_V, range=(0, 256))
        hs_vector = hs_hist.ravel().astype(np.float32)
        v_vector = v_hist.astype(np.float32)
        hs_norm, v_norm = np.linalg.norm(hs_vector), np.linalg.norm(v_vector)
        if hs_norm > 0:
            hs_vector /= hs_norm
        if v_norm > 0:
            v_vector /= v_norm
        vector = np.concatenate([hs_vector * APPEARANCE_WEIGHT_HS, v_vector * APPEARANCE_WEIGHT_V])
        norm = np.linalg.norm(vector)
        return vector / norm if norm > 0 else None

    # ------------------------------------------------------------------ so khớp
    def _is_teleport(self, track, entry, now_ms) -> bool:
        """ByteTrack có đang dùng lại ``raw_id`` cũ cho một xe ở chỗ khác không."""
        if now_ms is None or "last_ms" not in track or entry["point"] is None:
            return False
        gap_ms = max(0.0, float(now_ms - track["last_ms"]))
        last_point = track["last_point"]
        vx, vy = track["velocity"]
        predicted = (last_point[0] + vx * gap_ms, last_point[1] + vy * gap_ms)
        point = entry["point"]
        distance = math.hypot(point[0] - predicted[0], point[1] - predicted[1])
        last_bbox = track.get("bbox") or entry["bbox"]
        speed = math.hypot(vx, vy)
        limit = max(
            TELEPORT_MIN_PX,
            TELEPORT_DIAG_FACTOR * _bbox_diag(last_bbox)
            + TELEPORT_SPEED_FACTOR * speed * min(gap_ms, float(TELEPORT_MAX_GAP_MS)),
        )
        if distance > limit:
            return True
        appearance = entry["appearance"]
        track_appearance = track.get("appearance")
        if (appearance is not None and track_appearance is not None
                and entry["bbox"] is not None and last_bbox is not None
                and _box_iou(last_bbox, entry["bbox"]) < TELEPORT_IOU
                and _appearance_distance(track_appearance, appearance) > TELEPORT_APPEARANCE_DIST):
            return True
        return False

    def _pair_cost(self, entry, track, gap_ms, strict: bool) -> float | None:
        """Chi phí ghép một detection với một track đã mất, ``None`` nếu không hợp lệ."""
        point, bbox = entry["point"], entry["bbox"]
        last_point, last_bbox = track.get("last_point"), track.get("bbox")
        if point is None or last_point is None:
            return None
        vx, vy = track["velocity"]
        predicted = (last_point[0] + vx * gap_ms, last_point[1] + vy * gap_ms)
        dist_predicted = math.hypot(point[0] - predicted[0], point[1] - predicted[1])
        dist_last = math.hypot(point[0] - last_point[0], point[1] - last_point[1])
        # Bao kép: vừa đúng hướng dự đoán (xe đang chạy) vừa đúng chỗ vừa thấy
        # (xe phanh dừng đèn đỏ), nên cả hai kiểu rớt frame đều nối lại được.
        distance = min(dist_predicted, dist_last)
        diag = _bbox_diag(last_bbox)
        iou = _box_iou(last_bbox, bbox) if last_bbox is not None and bbox is not None else 0.0
        if strict:
            gate = max(30.0, 0.9 * diag)
            area_limit, appearance_limit = BRIDGE_MAX_AREA_RATIO, BRIDGE_MAX_APPEARANCE_DIST
            if iou < BRIDGE_MIN_IOU and distance > gate:
                return None
        else:
            gate = max(STITCH_MIN_PX, 1.8 * diag + 0.35 * math.hypot(vx, vy) * min(gap_ms, 1000.0))
            area_limit, appearance_limit = MAX_AREA_RATIO, MAX_APPEARANCE_DIST
            if distance > gate:
                return None
        area_ratio = _area_ratio(last_bbox, bbox)
        if area_ratio is not None and area_ratio > area_limit:
            return None
        appearance = entry["appearance"]
        track_appearance = track.get("appearance")
        appearance_distance = 0.0
        if appearance is not None and track_appearance is not None:
            appearance_distance = _appearance_distance(track_appearance, appearance)
            if appearance_distance > appearance_limit and iou < IOU_BYPASS_APPEARANCE:
                return None
        normalized_distance = distance / max(gate, 1e-6)
        return (
            normalized_distance
            + 0.6 * appearance_distance
            + 0.2 * ((area_ratio or 1.0) - 1.0)
            - 0.3 * iou
        )

    def _solve(self, pending, candidates, strict: bool) -> dict[int, int]:
        """Ghép tối ưu toàn cục (Hungarian); trả về {index detection: index track}."""
        if not pending or not candidates:
            return {}
        costs = np.full((len(pending), len(candidates)), _INFEASIBLE, dtype=np.float64)
        for row, entry in enumerate(pending):
            for column, (_, track, gap_ms) in enumerate(candidates):
                score = self._pair_cost(entry, track, gap_ms, strict)
                if score is not None:
                    costs[row, column] = score
        rows, columns = linear_sum_assignment(costs)
        return {
            int(row): int(column) for row, column in zip(rows, columns)
            if costs[row, column] < _INFEASIBLE * 0.5
        }

    def _lost_candidates(self, now_ms, claimed: set[int], max_gap_ms: float,
                         confirmed_only: bool) -> list[tuple[int, dict, float]]:
        candidates = []
        for stable_id, track in self._tracks.items():
            if stable_id in claimed or track["last_seen"] == self._frame:
                continue
            if confirmed_only and track["age"] < self.min_frames:
                continue
            if now_ms is None:
                if self._frame - track["last_seen"] > 10:
                    continue
                gap_ms = 0.0
            else:
                if "last_ms" not in track:
                    continue
                gap_ms = float(now_ms - track["last_ms"])
                if not 0 <= gap_ms <= max_gap_ms:
                    continue
            candidates.append((stable_id, track, gap_ms))
        return candidates

    def _next_id(self, claimed: set[int]) -> int:
        while self._next_direct_id in self._tracks or self._next_direct_id in claimed:
            self._next_direct_id += 1
        sid = self._next_direct_id
        self._next_direct_id += 1
        claimed.add(sid)
        return sid

    def _match_direct(self, entries, now_ms, claimed: set[int]):
        """Ghép trực tiếp từ box YOLO (không qua ByteTrack): hiện nhãn ngay ở Frame 1."""
        high_entries = [
            entry for entry in entries
            if not entry["skip"] and entry["confidence"] >= self.new_track_conf
        ]
        if high_entries:
            candidates = self._lost_candidates(now_ms, claimed, self.stitch_max_gap_ms, confirmed_only=False)
            matches = self._solve(high_entries, candidates, strict=False)
            for row, column in matches.items():
                sid = candidates[column][0]
                high_entries[row]["stable"] = sid
                claimed.add(sid)
            for entry in high_entries:
                if entry["stable"] is None:
                    entry["stable"] = self._next_id(claimed)

        low_entries = [
            entry for entry in entries
            if not entry["skip"] and entry["stable"] is None and entry["confidence"] < self.new_track_conf
        ]
        if low_entries:
            candidates = self._lost_candidates(now_ms, claimed, BRIDGE_MAX_GAP_MS, confirmed_only=True)
            matches = self._solve(low_entries, candidates, strict=True)
            for row, column in matches.items():
                sid = candidates[column][0]
                low_entries[row]["stable"] = sid
                low_entries[row]["bridged"] = True
                claimed.add(sid)

    def _attach(self, entry, stable_id: int, claimed: set[int]):
        """Gắn một ``raw_id`` vào ID ổn định (mỗi ID ổn định chỉ có một ``raw_id``)."""
        raw_id = entry["raw_id"]
        if raw_id is not None:
            self._alias = {raw: tid for raw, tid in self._alias.items() if tid != stable_id}
            self._alias[raw_id] = stable_id
        entry["stable"] = stable_id
        claimed.add(stable_id)

    def _new_stable_id(self, entry, claimed: set[int]):
        raw_id = entry["raw_id"]
        stable_id = raw_id
        if stable_id in self._tracks:
            # ID của ByteTrack đã thuộc một xe khác: cấp ID riêng cho xe mới.
            self._spare_id += 1
            stable_id = self._spare_id
        self._alias = {raw: tid for raw, tid in self._alias.items() if tid != stable_id}
        if raw_id is not None:
            self._alias[raw_id] = stable_id
        entry["stable"] = stable_id
        claimed.add(stable_id)

    # ------------------------------------------------------------------ 3 vòng ghép
    def _match_known_ids(self, entries, now_ms, claimed: set[int]):
        """Pass 1: giữ ``raw_id`` đang hoạt động trước khi xét bất cứ ID mới nào."""
        for entry in entries:
            raw_id = entry["raw_id"]
            if raw_id is None or entry["skip"]:
                continue
            stable_id = self._alias.get(raw_id)
            if stable_id is None:
                continue
            track = self._tracks.get(stable_id)
            if track is None:
                self._alias.pop(raw_id, None)
                continue
            if stable_id in claimed:
                continue
            if self._is_teleport(track, entry, now_ms):
                # ByteTrack tái sử dụng raw_id cũ cho xe ở chỗ khác: gỡ alias để
                # Pass 2 trả ID ổn định này về đúng chủ của nó.
                self._alias.pop(raw_id, None)
                continue
            entry["stable"] = stable_id
            claimed.add(stable_id)

    def _match_new_ids(self, entries, now_ms, claimed: set[int]):
        """Pass 2: ghép ``raw_id`` mới vào track vừa mất, còn lại cấp ID mới."""
        pending = [
            entry for entry in entries
            if entry["stable"] is None and entry["raw_id"] is not None and not entry["skip"]
        ]
        if not pending:
            return
        candidates = self._lost_candidates(now_ms, claimed, self.stitch_max_gap_ms, confirmed_only=False)
        matches = self._solve(pending, candidates, strict=False)
        for row, column in matches.items():
            self._attach(pending[row], candidates[column][0], claimed)
        for entry in pending:
            if entry["stable"] is None:
                self._new_stable_id(entry, claimed)

    def _match_missing_ids(self, entries, now_ms, claimed: set[int]):
        """Pass 3: nối tạm box rớt ``conf`` vào track ĐÃ XÁC NHẬN vừa mất."""
        pending = [
            entry for entry in entries
            if entry["stable"] is None and entry["raw_id"] is None and not entry["skip"]
        ]
        if not pending or now_ms is None:
            return
        candidates = self._lost_candidates(now_ms, claimed, BRIDGE_MAX_GAP_MS, confirmed_only=True)
        matches = self._solve(pending, candidates, strict=True)
        for row, column in matches.items():
            entry = pending[row]
            entry["stable"] = candidates[column][0]
            entry["bridged"] = True
            claimed.add(entry["stable"])

    # ------------------------------------------------------------------ trạng thái
    def _observe(self, stable_id, vehicle_type, point, bbox, now_ms, appearance=None) -> dict:
        track = self._tracks.get(stable_id)
        if track is None:
            track = self._tracks[stable_id] = {
                "age": 0, "classes": Counter(),
                "raw": deque(maxlen=self.smooth_points),
                "trajectory": deque(maxlen=TRAJECTORY_POINTS),
                "velocity": (0.0, 0.0),
                "appearance": None,
            }
        if now_ms is not None:
            if "vel_ms" not in track:
                track["vel_ms"] = now_ms
                track["vel_point"] = point
            else:
                vel_dt = now_ms - track["vel_ms"]
                if vel_dt >= MIN_VELOCITY_DT_MS:
                    raw_vx = (point[0] - track["vel_point"][0]) / vel_dt
                    raw_vy = (point[1] - track["vel_point"][1]) / vel_dt
                    magnitude = (raw_vx ** 2 + raw_vy ** 2) ** 0.5
                    if magnitude > MAX_VELOCITY_PX_PER_MS:
                        raw_vx *= MAX_VELOCITY_PX_PER_MS / magnitude
                        raw_vy *= MAX_VELOCITY_PX_PER_MS / magnitude
                    old_vx, old_vy = track["velocity"]
                    track["velocity"] = (
                        old_vx + VELOCITY_EMA_ALPHA * (raw_vx - old_vx),
                        old_vy + VELOCITY_EMA_ALPHA * (raw_vy - old_vy),
                    )
                    track["vel_ms"] = now_ms
                    track["vel_point"] = point
            track["last_ms"] = now_ms
        track["last_point"] = point
        if bbox is not None:
            track["bbox"] = list(bbox)
        if appearance is not None:
            previous = track.get("appearance")
            if previous is None:
                track["appearance"] = appearance
            else:
                blended = APPEARANCE_EMA_ALPHA * appearance + (1 - APPEARANCE_EMA_ALPHA) * previous
                norm = np.linalg.norm(blended)
                track["appearance"] = blended / norm if norm > 0 else previous
        track["age"] += 1
        track["last_seen"] = self._frame
        track["missed_frames"] = 0
        track.pop("coast_bbox", None)
        track.pop("coast_ms", None)
        track["classes"][vehicle_type] += 1

        top_class, top_votes = track["classes"].most_common(1)[0]
        locked = track.get("locked_class")
        if locked is None:
            if track["age"] >= STICKY_CLASS_MIN_AGE:
                track["locked_class"] = top_class
            vehicle_label = top_class
        else:
            locked_votes = track["classes"][locked]
            if top_class != locked and top_votes >= 2 * max(1, locked_votes):
                track["locked_class"] = top_class
                vehicle_label = top_class
            else:
                vehicle_label = locked

        track["raw"].append(point)
        if self.smooth_alpha is not None:
            prev_smoothed = track.get("smoothed_point")
            if prev_smoothed is None:
                smoothed = [int(point[0]), int(point[1])]
            else:
                alpha = float(self.smooth_alpha)
                smoothed = [
                    round(alpha * point[0] + (1.0 - alpha) * prev_smoothed[0]),
                    round(alpha * point[1] + (1.0 - alpha) * prev_smoothed[1]),
                ]
            track["smoothed_point"] = smoothed
        else:
            count = len(track["raw"])
            smoothed = [
                round(sum(p[0] for p in track["raw"]) / count),
                round(sum(p[1] for p in track["raw"]) / count),
            ]
        track["trajectory"].append(smoothed)
        return {
            "track_id": stable_id,
            "confirmed": track["age"] >= self.min_frames,
            "vehicle_type": vehicle_label,
            "ground_point_xy": smoothed,
            "trajectory_xy": list(track["trajectory"]),
            "velocity_px_per_ms": [round(float(track["velocity"][0]), 4), round(float(track["velocity"][1]), 4)],
        }

    def coasted_tracks(self, now_ms: int, frame_size=None, roi_polygons=None) -> list[dict]:
        """Giữ khung & nhãn cố định cho track đã xác nhận tạm rớt 1 vài frame.

        Các bản ghi này gắn ``observation_kind="prediction"`` nên UI hiển thị liền mạch
        còn 3 luật giao thông (chỉ xét ``"detection"``) không bao giờ tạo vi phạm giả.
        """
        coasted = []
        for stable_id, track in self._tracks.items():
            if track["last_seen"] == self._frame or track["age"] < self.min_frames:
                continue
            last_bbox = track.get("bbox")
            last_ms = track.get("last_ms")
            if last_bbox is None or last_ms is None:
                continue
            gap_ms = now_ms - last_ms
            speed = math.hypot(track["velocity"][0], track["velocity"][1])
            max_coast_ms = self.coast_static_ms if speed < COAST_STATIC_SPEED else self.coast_moving_ms
            if not 0 < gap_ms <= max_coast_ms:
                continue

            missed = track.get("missed_frames", 0) + 1
            track["missed_frames"] = missed
            prev_coast_ms = track.get("coast_ms", last_ms)
            dt_step = max(0.0, min(float(now_ms - prev_coast_ms), 250.0))
            decay = COAST_VELOCITY_DECAY ** missed
            dx = round(track["velocity"][0] * decay * dt_step)
            dy = round(track["velocity"][1] * decay * dt_step)
            base = track.get("coast_bbox") or last_bbox
            bx1, by1, bx2, by2 = base[0] + dx, base[1] + dy, base[2] + dx, base[3] + dy
            if frame_size is not None:
                fw, fh = int(frame_size[0]), int(frame_size[1])
                bw, bh = bx2 - bx1, by2 - by1
                bx1 = max(0, min(fw - max(1, bw), bx1))
                by1 = max(0, min(fh - max(1, bh), by1))
                bx2 = min(fw, bx1 + bw)
                by2 = min(fh, by1 + bh)
                if bx2 <= bx1 or by2 <= by1:
                    continue
            proj_box = [int(bx1), int(by1), int(bx2), int(by2)]
            ground_point = [(proj_box[0] + proj_box[2]) // 2, proj_box[3]]
            if roi_polygons and not any(point_in_polygon(ground_point, poly) for poly in roi_polygons):
                continue
            track["coast_bbox"] = proj_box
            track["coast_ms"] = now_ms
            vehicle_label = track.get("locked_class") or track["classes"].most_common(1)[0][0]
            coasted.append({
                "track_id": stable_id,
                "track_source": "yolo",
                "vehicle_type": vehicle_label,
                "class_confidence": 0.0,
                "bbox_xyxy": proj_box,
                "ground_point_xy": ground_point,
                "trajectory_xy": list(track["trajectory"]),
                "velocity_px_per_ms": [0.0, 0.0],
                "confirmed": True,
                "observation_kind": "prediction",
            })
        return coasted

    def update_frame(self, detections, now_ms: int | None = None, frame=None,
                     allow_stitch: bool = True, direct_tracking: bool = False) -> list[dict]:
        """Xử lý toàn bộ box của một frame; trả về trạng thái theo đúng thứ tự vào.

        ``detections`` là list dict có ``raw_id`` (int hoặc None), ``vehicle_type``,
        ``bbox_xyxy`` và tuỳ chọn ``point`` (mặc định là trung điểm cạnh đáy box).
        Khi ``direct_tracking=True``, tự ghép & cấp ID trực tiếp không phụ thuộc ByteTrack.
        """
        entries = []
        for detection in detections:
            bbox = detection.get("bbox_xyxy")
            if bbox is not None:
                bbox = [int(round(float(value))) for value in bbox[:4]]
            point = detection.get("point")
            if point is None:
                point = detection.get("ground_point_xy")
            if point is None and bbox is not None:
                point = [(bbox[0] + bbox[2]) // 2, bbox[3]]
            if point is not None:
                point = [int(round(float(point[0]))), int(round(float(point[1])))]
            entries.append({
                "raw_id": detection.get("raw_id"),
                "confidence": float(detection.get("class_confidence", detection.get("confidence", 1.0))),
                "vehicle_type": detection.get("vehicle_type") or "vehicle",
                "bbox": bbox,
                "point": point,
                "appearance": self._extract_appearance(frame, bbox),
                "stable": None,
                "bridged": False,
                # Không có toạ độ thì không thể ghép: giữ nguyên trạng thái untracked.
                "skip": bbox is None and point is None,
            })
        claimed: set[int] = set()
        if direct_tracking:
            self._match_direct(entries, now_ms, claimed)
        else:
            self._match_known_ids(entries, now_ms, claimed)
            if allow_stitch:
                self._match_new_ids(entries, now_ms, claimed)
                self._match_missing_ids(entries, now_ms, claimed)
            else:
                for entry in entries:
                    if entry["stable"] is None and entry["raw_id"] is not None and not entry["skip"]:
                        self._new_stable_id(entry, claimed)
        results = []
        for entry in entries:
            if entry["stable"] is None or entry["point"] is None:
                results.append({
                    "track_id": None, "confirmed": False, "bridged": False,
                    "vehicle_type": entry["vehicle_type"],
                    "ground_point_xy": entry["point"], "trajectory_xy": [],
                    "velocity_px_per_ms": [0.0, 0.0],
                })
                continue
            state = self._observe(
                entry["stable"], entry["vehicle_type"], entry["point"],
                entry["bbox"], now_ms, entry["appearance"],
            )
            state["bridged"] = entry["bridged"]
            results.append(state)
        return results

    def update(self, track_id: int, vehicle_type: str, point: list[int],
               bbox: list[int] | None = None, now_ms: int | None = None) -> dict:
        """Cập nhật một box (tương thích ngược với code cũ)."""
        detection = {
            "raw_id": track_id, "vehicle_type": vehicle_type,
            "point": list(point), "bbox_xyxy": bbox,
        }
        allow_stitch = bbox is not None and now_ms is not None
        return self.update_frame([detection], now_ms, frame=None, allow_stitch=allow_stitch)[0]
