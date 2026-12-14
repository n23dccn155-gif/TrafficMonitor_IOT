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
FORGET_AFTER_FRAMES = 300        # quên track đã mất quá lâu để bộ nhớ không tăng mãi
UNCONFIRMED_FORGET_AFTER_FRAMES = 15  # track chưa xác nhận (nhiễu 1 frame) tự hủy sớm
HIDDEN_TENTATIVE_FORGET_FRAMES = 2    # box mặt đường ẩn ở frame 1 biến mất -> hủy ngay và trả ID
UNCONFIRMED_STITCH_MAX_GAP_MS = 1000  # track chưa xác nhận chỉ nối trong 1s, không giữ 4s
STITCH_MAX_GAP_MS = 4000         # track mất lâu hơn mức này thì không nối ID nữa
BRIDGE_MAX_GAP_MS = 1200    # cửa sổ nối box rớt conf (raw_id is None)
COAST_MOVING_MS = 1600      # giữ nhãn hiển thị khi xe đang chạy bị rớt frame
COAST_STATIC_MS = 2000      # giữ nhãn hiển thị khi xe đứng yên (chờ đèn đỏ) bị rớt frame
COAST_STATIC_SPEED = 0.03   # px/ms (~30 px/s) -> coi là xe đứng yên
COAST_VELOCITY_DECAY = 0.82 # giảm chấn vận tốc mỗi frame rớt để box không tụt xa
STICKY_CLASS_MIN_AGE = 3    # chốt nhãn loại xe sau N lần thấy để không nhấp nháy car/truck
STITCH_MIN_PX = 45.0        # bán kính nối ID tối thiểu quanh vị trí dự đoán
MIN_VELOCITY_DT_MS = 25     # bỏ qua chênh lệch thời gian quá nhỏ (jitter timestamp)
VELOCITY_EMA_ALPHA = 0.65   # làm mượt vận tốc phản ứng nhanh khi xe vọt ga hoặc cua gấp
MAX_VELOCITY_PX_PER_MS = 2.0  # kẹp biên vận tốc (px/ms), tránh nhảy cóc phi thực tế

VISUAL_TRACK_SCALE = 0.25
VISUAL_TRACK_MIN_SCORE = 0.68
VISUAL_TRACK_MAX_APPEARANCE_DIST = 0.35
VISUAL_TRACK_MAX_IOU_ACTIVE = 0.25
VISUAL_TRACK_INNER_RATIO = 0.85

VISUAL_STATIC_MIN_SCORE = 0.72
VISUAL_STATIC_MIN_IOU = 0.65
VISUAL_STATIC_MAX_APPEARANCE_DIST = 0.38

ACTIVE_LOCK_GAP_MS = 600
ACTIVE_LOCK_MIN_IOU = 0.30
ACTIVE_LOCK_MAX_DIST_DIAG = 0.75
ACTIVE_LOCK_MAX_APP_DIST = 0.42
STILL_HERE_MIN_SCORE = 0.72
OCCUPIED_SLOT_IOU = 0.25
BURST_ACCEL_MAX_GAP_MS = 700
BURST_ACCEL_MAX_APP_DIST = 0.28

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
MAX_APPEARANCE_DIST = 0.38
IOU_BYPASS_APPEARANCE = 0.40   # ngưỡng IoU cao cho phép nới nhẹ độ lệch màu khi rung sáng liên tiếp
HIGH_IOU_MAX_APPEARANCE_DIST = 0.52  # trần màu tối đa ngay cả khi trùng khít (chống tráo xe khác màu)
HIGH_IOU_BYPASS_MAX_GAP_MS = 250     # mất dấu > 250ms phải khớp màu chặt dù đặt lại đúng vị trí cũ
BRIDGE_MAX_AREA_RATIO = 2.2
BRIDGE_MAX_APPEARANCE_DIST = 0.38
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
    """Khoảng cách ngoại hình kết hợp histogram HSV+V và màu trung bình CIE Lab."""
    if a is None or b is None:
        return 0.0
    if isinstance(a, dict) and isinstance(b, dict):
        hist_dist = float(np.clip(1.0 - float(np.dot(a["hist"], b["hist"])), 0.0, 1.0))
        lab_a, lab_b = a.get("lab_mean"), b.get("lab_mean")
        if lab_a is None or lab_b is None:
            return hist_dist
        dl = abs(float(lab_a[0]) - float(lab_b[0])) / 160.0
        dab = math.hypot(float(lab_a[1]) - float(lab_b[1]), float(lab_a[2]) - float(lab_b[2])) / 70.0
        lab_dist = min(1.0, max(dl, dab))
        return float(np.clip(max(hist_dist, 0.75 * lab_dist + 0.25 * hist_dist), 0.0, 1.0))
    vec_a = a["hist"] if isinstance(a, dict) else a
    vec_b = b["hist"] if isinstance(b, dict) else b
    return float(np.clip(1.0 - float(np.dot(vec_a, vec_b)), 0.0, 1.0))


def _box_in_polygons(bbox, polygons) -> bool:
    if not polygons:
        return True
    x1, y1, x2, y2 = bbox
    cx, cy = (x1 + x2) // 2, (y1 + y2) // 2
    bw, bh = max(1, x2 - x1), max(1, y2 - y1)
    pts = ([cx, y2], [cx, cy], [cx, y1 + bh // 4], [x1 + bw // 4, cy], [x2 - bw // 4, cy])
    return any(point_in_polygon(pt, poly) for pt in pts for poly in polygons)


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
        """Gọi mỗi frame; quên track mất lâu và thu hồi ID của box ẩn 1-frame chưa từng hiển thị."""
        self._frame += 1
        stale: set[int] = set()
        reclaimed_hidden: set[int] = set()
        for tid, track in self._tracks.items():
            idle = self._frame - max(track["last_seen"], track.get("last_alive_frame", track["last_seen"]))
            unconfirmed = track["age"] < self.min_frames
            if unconfirmed and track.get("hidden_tentative"):
                if idle > HIDDEN_TENTATIVE_FORGET_FRAMES:
                    stale.add(tid)
                    reclaimed_hidden.add(tid)
            elif unconfirmed:
                if idle > UNCONFIRMED_FORGET_AFTER_FRAMES:
                    stale.add(tid)
            elif idle > FORGET_AFTER_FRAMES:
                stale.add(tid)
        for tid in stale:
            del self._tracks[tid]
        while self._next_direct_id > 1 and (self._next_direct_id - 1) in reclaimed_hidden:
            self._next_direct_id -= 1
        self._alias = {raw: tid for raw, tid in self._alias.items() if tid not in stale}

    @staticmethod
    def _effective_last_ms(track) -> int | None:
        if "last_ms" not in track:
            return None
        return max(track["last_ms"], track.get("static_confirmed_ms", track["last_ms"]))

    # ------------------------------------------------------------------ ngoại hình
    def _extract_appearance(self, frame, bbox) -> dict | None:
        """Đặc trưng ngoại hình: histogram HxS + V (56 chiều) kết hợp màu trung bình CIE Lab."""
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
        longest = max(crop.shape[:2])
        if longest > APPEARANCE_MAX_SIDE:
            scale = APPEARANCE_MAX_SIDE / longest
            crop = cv2.resize(
                crop,
                (max(1, round(crop.shape[1] * scale)), max(1, round(crop.shape[0] * scale))),
                interpolation=cv2.INTER_AREA,
            )
        hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
        lab = cv2.cvtColor(crop, cv2.COLOR_BGR2LAB)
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
        if norm <= 0:
            return None
        lab_mean = lab.reshape(-1, 3).mean(axis=0).astype(np.float32)
        return {"hist": vector / norm, "lab_mean": lab_mean}

    def _extract_template(self, frame, bbox) -> tuple[np.ndarray, float, int, int] | None:
        """Cắt phần lõi ảnh xám thu nhỏ để bám nhanh bằng matchTemplate khi YOLO bị blur."""
        if frame is None or bbox is None:
            return None
        frame_h, frame_w = frame.shape[:2]
        x1, y1, x2, y2 = (int(round(float(v))) for v in bbox[:4])
        x1, x2 = max(0, min(x1, frame_w)), max(0, min(x2, frame_w))
        y1, y2 = max(0, min(y1, frame_h)), max(0, min(y2, frame_h))
        bw, bh = x2 - x1, y2 - y1
        if bw < 8 or bh < 8:
            return None
        cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
        iw, ih = bw * VISUAL_TRACK_INNER_RATIO, bh * VISUAL_TRACK_INNER_RATIO
        ix1, iy1 = max(x1, int(round(cx - iw / 2))), max(y1, int(round(cy - ih / 2)))
        ix2, iy2 = min(x2, int(round(cx + iw / 2))), min(y2, int(round(cy + ih / 2)))
        crop = frame[iy1:iy2, ix1:ix2]
        if crop.size == 0 or crop.shape[0] < 8 or crop.shape[1] < 8:
            return None
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        scale = min(0.5, max(VISUAL_TRACK_SCALE, 10.0 / max(1, min(gray.shape[0], gray.shape[1]))))
        tw = max(6, round(gray.shape[1] * scale))
        th = max(6, round(gray.shape[0] * scale))
        tpl_gray = cv2.resize(gray, (tw, th), interpolation=cv2.INTER_AREA)
        return tpl_gray, scale, ix1 - x1, iy1 - y1

    # ------------------------------------------------------------------ so khớp
    def _match_template_patch(self, track, frame, center_bbox, pad: int) -> tuple[float, list[int]] | None:
        """Tìm vị trí khớp nhất của mẫu ảnh xám quanh ``center_bbox`` trong biên ``pad``."""
        tpl_pack = track.get("template")
        if frame is None or tpl_pack is None or center_bbox is None:
            return None
        tpl_gray, scale, off_x, off_y = tpl_pack
        bw = max(1, int(center_bbox[2] - center_bbox[0]))
        bh = max(1, int(center_bbox[3] - center_bbox[1]))
        fh, fw = frame.shape[:2]
        sx1 = max(0, min(fw - 1, int(center_bbox[0]) - pad))
        sy1 = max(0, min(fh - 1, int(center_bbox[1]) - pad))
        sx2 = max(sx1 + 1, min(fw, int(center_bbox[0]) + bw + pad))
        sy2 = max(sy1 + 1, min(fh, int(center_bbox[1]) + bh + pad))
        search_bgr = frame[sy1:sy2, sx1:sx2]
        if search_bgr.size == 0:
            return None
        search_gray = cv2.cvtColor(search_bgr, cv2.COLOR_BGR2GRAY)
        sw = max(1, round(search_gray.shape[1] * scale))
        sh = max(1, round(search_gray.shape[0] * scale))
        if sw < tpl_gray.shape[1] or sh < tpl_gray.shape[0]:
            return None
        search_scaled = cv2.resize(search_gray, (sw, sh), interpolation=cv2.INTER_AREA)
        res = cv2.matchTemplate(search_scaled, tpl_gray, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(res)
        cand_x1 = sx1 + int(round(max_loc[0] / scale)) - off_x
        cand_y1 = sy1 + int(round(max_loc[1] / scale)) - off_y
        cand_x1 = max(0, min(fw - bw, cand_x1))
        cand_y1 = max(0, min(fh - bh, cand_y1))
        cand_box = [int(cand_x1), int(cand_y1), int(min(fw, cand_x1 + bw)), int(min(fh, cand_y1 + bh))]
        return float(max_val), cand_box

    def _is_template_still_at(self, track, frame, bbox=None, pad: int = 12,
                              min_score: float = STILL_HERE_MIN_SCORE) -> bool:
        """Kiểm tra xe của ``track`` có vẫn đang đứng nguyên tại vị trí cũ hay đã rời đi."""
        ref = bbox or track.get("visual_bbox") or track.get("bbox")
        if frame is None or ref is None:
            return False
        tpl_pack = track.get("template")
        track_app = track.get("appearance")
        if tpl_pack is not None and float(np.std(tpl_pack[0])) >= 4.0:
            hit = self._match_template_patch(track, frame, ref, pad)
            if hit is None or hit[0] < min_score:
                return False
            if track_app is not None:
                cand_app = self._extract_appearance(frame, hit[1])
                if cand_app is not None and _appearance_distance(track_app, cand_app) > VISUAL_STATIC_MAX_APPEARANCE_DIST:
                    return False
            return True
        if track_app is not None:
            cand_app = self._extract_appearance(frame, ref)
            if cand_app is not None and _appearance_distance(track_app, cand_app) <= 0.16:
                return True
        return False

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

    def _pair_cost(self, entry, track, gap_ms, strict: bool, mode: str = "stitch",
                   track_id: int | None = None, frame=None, occupied_slots=None) -> float | None:
        """Chi phí ghép một detection với một track đã mất, ``None`` nếu không hợp lệ."""
        point, bbox = entry["point"], entry["bbox"]
        last_point, last_bbox = track.get("last_point"), track.get("bbox")
        if point is None or last_point is None:
            return None
        vx, vy = track["velocity"]
        speed = math.hypot(vx, vy)
        predicted = (last_point[0] + vx * min(gap_ms, 900.0), last_point[1] + vy * min(gap_ms, 900.0))
        dist_predicted = math.hypot(point[0] - predicted[0], point[1] - predicted[1])
        dist_last = math.hypot(point[0] - last_point[0], point[1] - last_point[1])
        distance = dist_last if speed < COAST_STATIC_SPEED else min(dist_predicted, dist_last)
        ref_bbox = track.get("visual_bbox") or last_bbox
        diag = max(1.0, _bbox_diag(ref_bbox or bbox))
        iou = _box_iou(last_bbox, bbox) if last_bbox is not None and bbox is not None else 0.0
        v_point = track.get("visual_point")
        v_bbox = track.get("visual_bbox")
        v_ms = track.get("visual_ms")
        dist_visual = None
        if v_point is not None and v_ms is not None and v_ms >= track.get("last_ms", 0):
            dist_visual = math.hypot(point[0] - v_point[0], point[1] - v_point[1])
            distance = min(distance, dist_visual)
            if v_bbox is not None and bbox is not None:
                iou = max(iou, _box_iou(v_bbox, bbox))

        area_ratio = _area_ratio(last_bbox, bbox)
        appearance = entry["appearance"]
        track_appearance = track.get("appearance")
        appearance_distance = (
            _appearance_distance(track_appearance, appearance)
            if appearance is not None and track_appearance is not None else 0.0
        )

        if mode == "active_lock":
            if area_ratio is not None and area_ratio > MAX_AREA_RATIO:
                return None
            max_dist = (0.45 * diag) if speed < COAST_STATIC_SPEED else max(35.0, ACTIVE_LOCK_MAX_DIST_DIAG * diag)
            if iou >= ACTIVE_LOCK_MIN_IOU:
                if appearance is not None and track_appearance is not None:
                    max_app = (
                        HIGH_IOU_MAX_APPEARANCE_DIST
                        if (iou >= 0.45 and gap_ms <= HIGH_IOU_BYPASS_MAX_GAP_MS)
                        else ACTIVE_LOCK_MAX_APP_DIST
                    )
                    if appearance_distance > max_app:
                        return None
            elif distance <= max_dist:
                max_app = 0.35 if speed < COAST_STATIC_SPEED else ACTIVE_LOCK_MAX_APP_DIST
                if appearance is not None and track_appearance is not None and appearance_distance > max_app:
                    return None
            else:
                return None
            return (distance / max(diag, 50.0)) + 0.8 * appearance_distance - 0.6 * iou

        if strict:
            gate = max(30.0, 0.9 * diag)
            area_limit, appearance_limit = BRIDGE_MAX_AREA_RATIO, BRIDGE_MAX_APPEARANCE_DIST
            if iou < BRIDGE_MIN_IOU and distance > gate:
                return None
        else:
            area_limit, appearance_limit = MAX_AREA_RATIO, MAX_APPEARANCE_DIST
            # Chống nhảy ID chéo xe: nếu xe cũ vẫn còn đứng nguyên chỗ cũ trên ảnh thì cấm stitch ra xa.
            if frame is not None and distance > 1.0 * diag and iou < 0.20:
                if self._is_template_still_at(track, frame, ref_bbox):
                    return None
            # Cấm track đang chạy cướp chỗ của xe khác đang đứng yên/giữ khóa tại vị trí đó.
            if bbox is not None and distance > 1.0 * diag and occupied_slots:
                for other_sid, slot_bbox in occupied_slots:
                    if other_sid != track_id and _box_iou(bbox, slot_bbox) >= OCCUPIED_SLOT_IOU:
                        return None
            if speed < 0.05:
                gate = max(STITCH_MIN_PX, 1.3 * diag)
                if distance > gate:
                    burst_gate = max(240.0, 2.0 * diag + 0.25 * gap_ms)
                    can_burst = (
                        gap_ms <= BURST_ACCEL_MAX_GAP_MS
                        and distance <= burst_gate
                        and (appearance is None or track_appearance is None or appearance_distance <= BURST_ACCEL_MAX_APP_DIST)
                    )
                    if not can_burst:
                        return None
            else:
                gate = min(max(260.0, 3.0 * diag), max(60.0, 1.6 * diag + 0.55 * speed * min(gap_ms, 900.0)))
                if distance > gate:
                    return None
                # Xe đang chạy nhanh nếu nhảy xa (> 1.3*diag) phải đi cùng hướng vận tốc cũ.
                if (speed >= 0.08 and dist_last > 1.3 * diag
                        and (dist_visual is None or dist_visual > 1.3 * diag)):
                    disp_x = point[0] - last_point[0]
                    disp_y = point[1] - last_point[1]
                    disp_mag = math.hypot(disp_x, disp_y)
                    if disp_mag > 1e-6:
                        cos_dir = (disp_x * vx + disp_y * vy) / (disp_mag * speed)
                        if cos_dir < 0.30:
                            return None

        if area_ratio is not None and area_ratio > area_limit:
            return None
        if appearance is not None and track_appearance is not None:
            effective_app_limit = (
                max(appearance_limit, HIGH_IOU_MAX_APPEARANCE_DIST)
                if (iou >= IOU_BYPASS_APPEARANCE and gap_ms <= HIGH_IOU_BYPASS_MAX_GAP_MS)
                else appearance_limit
            )
            if appearance_distance > effective_app_limit:
                return None
        size_norm_dist = distance / max(diag, 50.0)
        return (
            size_norm_dist
            + 1.2 * appearance_distance
            + 0.25 * ((area_ratio or 1.0) - 1.0)
            + 0.0003 * gap_ms
            - 0.5 * iou
        )

    def _solve(self, pending, candidates, strict: bool, mode: str = "stitch",
               frame=None, occupied_slots=None) -> dict[int, int]:
        """Ghép tối ưu toàn cục (Hungarian); trả về {index detection: index track}."""
        if not pending or not candidates:
            return {}
        costs = np.full((len(pending), len(candidates)), _INFEASIBLE, dtype=np.float64)
        for row, entry in enumerate(pending):
            for column, (sid, track, gap_ms) in enumerate(candidates):
                score = self._pair_cost(
                    entry, track, gap_ms, strict, mode=mode,
                    track_id=sid, frame=frame, occupied_slots=occupied_slots,
                )
                if score is not None:
                    costs[row, column] = score
        rows, columns = linear_sum_assignment(costs)
        return {
            int(row): int(column) for row, column in zip(rows, columns)
            if costs[row, column] < _INFEASIBLE * 0.5
        }

    def _lost_candidates(self, now_ms, claimed: set[int], max_gap_ms: float,
                         confirmed_only: bool, active_lock_only: bool = False) -> list[tuple[int, dict, float]]:
        candidates = []
        for stable_id, track in self._tracks.items():
            if stable_id in claimed or track["last_seen"] == self._frame:
                continue
            if confirmed_only and track["age"] < self.min_frames:
                continue
            if now_ms is None:
                if self._frame - max(track["last_seen"], track.get("last_alive_frame", track["last_seen"])) > 10:
                    continue
                gap_ms = 0.0
            else:
                eff_last_ms = self._effective_last_ms(track)
                if eff_last_ms is None:
                    continue
                gap_ms = float(now_ms - eff_last_ms)
                eff_max_gap = (
                    min(max_gap_ms, float(UNCONFIRMED_STITCH_MAX_GAP_MS))
                    if track["age"] < self.min_frames else max_gap_ms
                )
                if active_lock_only:
                    if not (0 <= gap_ms <= ACTIVE_LOCK_GAP_MS or (track.get("static_locked") and 0 <= gap_ms <= eff_max_gap)):
                        continue
                elif not 0 <= gap_ms <= eff_max_gap:
                    continue
            candidates.append((stable_id, track, gap_ms))
        return candidates

    def _occupied_slots(self, claimed: set[int], entries=None, frame=None) -> list[tuple[int, list[int]]]:
        """Các vị trí thực sự đang có xe chiếm chỗ trong frame hiện tại (đã match hoặc còn ngồi nguyên tại chỗ)."""
        slots: list[tuple[int, list[int]]] = []
        claimed_boxes = {}
        if entries:
            for e in entries:
                if e.get("stable") is not None and e.get("bbox") is not None:
                    claimed_boxes[e["stable"]] = e["bbox"]
        for sid, track in self._tracks.items():
            if sid in claimed_boxes:
                slots.append((sid, claimed_boxes[sid]))
                continue
            if sid in claimed:
                ref = track.get("visual_bbox") or track.get("bbox")
                if ref is not None:
                    slots.append((sid, ref))
                continue
            ref = track.get("visual_bbox") or track.get("bbox")
            if ref is None:
                continue
            if track.get("static_locked"):
                if frame is None or self._is_template_still_at(track, frame, ref):
                    slots.append((sid, ref))
        return slots

    def _next_id(self, claimed: set[int]) -> int:
        while self._next_direct_id in self._tracks or self._next_direct_id in claimed:
            self._next_direct_id += 1
        sid = self._next_direct_id
        self._next_direct_id += 1
        claimed.add(sid)
        return sid

    def _match_direct(self, entries, now_ms, claimed: set[int], frame=None):
        """Ghép trực tiếp 2 vòng: (1) khóa chặt xe tại chỗ/đang chạy mượt, (2) nối xe mất dấu."""
        high_entries = [
            entry for entry in entries
            if not entry["skip"] and entry["confidence"] >= self.new_track_conf
        ]
        if high_entries:
            # Vòng 1: khóa tại chỗ trước để xe chạy ngang không thể cướp ID của xe đứng yên.
            lock_candidates = self._lost_candidates(
                now_ms, claimed, self.stitch_max_gap_ms, confirmed_only=False, active_lock_only=True,
            )
            lock_matches = self._solve(high_entries, lock_candidates, strict=False, mode="active_lock")
            for row, column in lock_matches.items():
                sid = lock_candidates[column][0]
                high_entries[row]["stable"] = sid
                claimed.add(sid)

            # Vòng 2: nối các box còn lại với track mất dấu thực sự.
            unmatched = [entry for entry in high_entries if entry["stable"] is None]
            if unmatched:
                candidates = self._lost_candidates(now_ms, claimed, self.stitch_max_gap_ms, confirmed_only=False)
                occupied_slots = self._occupied_slots(claimed, entries=entries, frame=frame)
                matches = self._solve(
                    unmatched, candidates, strict=False, mode="stitch",
                    frame=frame, occupied_slots=occupied_slots,
                )
                for row, column in matches.items():
                    sid = candidates[column][0]
                    unmatched[row]["stable"] = sid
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
            matches = self._solve(low_entries, candidates, strict=True, frame=frame)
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

    def _match_new_ids(self, entries, now_ms, claimed: set[int], frame=None):
        """Pass 2: ghép ``raw_id`` mới vào track vừa mất, còn lại cấp ID mới."""
        pending = [
            entry for entry in entries
            if entry["stable"] is None and entry["raw_id"] is not None and not entry["skip"]
        ]
        if not pending:
            return
        candidates = self._lost_candidates(now_ms, claimed, self.stitch_max_gap_ms, confirmed_only=False)
        matches = self._solve(pending, candidates, strict=False, frame=frame, occupied_slots=self._occupied_slots(claimed, entries=entries, frame=frame))
        for row, column in matches.items():
            self._attach(pending[row], candidates[column][0], claimed)
        for entry in pending:
            if entry["stable"] is None:
                self._new_stable_id(entry, claimed)

    def _match_missing_ids(self, entries, now_ms, claimed: set[int], frame=None):
        """Pass 3: nối tạm box rớt ``conf`` vào track ĐÃ XÁC NHẬN vừa mất."""
        pending = [
            entry for entry in entries
            if entry["stable"] is None and entry["raw_id"] is None and not entry["skip"]
        ]
        if not pending or now_ms is None:
            return
        candidates = self._lost_candidates(now_ms, claimed, BRIDGE_MAX_GAP_MS, confirmed_only=True)
        matches = self._solve(pending, candidates, strict=True, frame=frame)
        for row, column in matches.items():
            entry = pending[row]
            entry["stable"] = candidates[column][0]
            entry["bridged"] = True
            claimed.add(entry["stable"])

    # ------------------------------------------------------------------ trạng thái
    def _observe(self, stable_id, vehicle_type, point, bbox, now_ms, appearance=None,
                 template=None, hidden_tentative: bool = False) -> dict:
        track = self._tracks.get(stable_id)
        if track is None:
            track = self._tracks[stable_id] = {
                "age": 0, "classes": Counter(),
                "raw": deque(maxlen=self.smooth_points),
                "trajectory": deque(maxlen=TRAJECTORY_POINTS),
                "velocity": (0.0, 0.0),
                "appearance": None,
                "template": None,
                "hidden_tentative": bool(hidden_tentative),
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
            track["static_confirmed_ms"] = now_ms
        track["last_point"] = point
        if bbox is not None:
            track["bbox"] = list(bbox)
        if appearance is not None:
            previous = track.get("appearance")
            if previous is None or not isinstance(previous, dict):
                track["appearance"] = appearance
            else:
                blended_hist = APPEARANCE_EMA_ALPHA * appearance["hist"] + (1 - APPEARANCE_EMA_ALPHA) * previous["hist"]
                norm = np.linalg.norm(blended_hist)
                blended_lab = APPEARANCE_EMA_ALPHA * appearance["lab_mean"] + (1 - APPEARANCE_EMA_ALPHA) * previous["lab_mean"]
                track["appearance"] = {
                    "hist": blended_hist / norm if norm > 0 else previous["hist"],
                    "lab_mean": blended_lab.astype(np.float32),
                }
        if template is not None:
            track["template"] = template
        track["age"] += 1
        if track["age"] >= self.min_frames or not hidden_tentative:
            track["hidden_tentative"] = False
        track["last_seen"] = self._frame
        track["last_alive_frame"] = self._frame
        track["missed_frames"] = 0
        track["static_locked"] = False
        track["static_miss_count"] = 0
        track.pop("coast_bbox", None)
        track.pop("coast_ms", None)
        track.pop("visual_bbox", None)
        track.pop("visual_point", None)
        track.pop("visual_ms", None)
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

    def _visual_static_verify(self, track, frame, now_ms: int, frame_size, roi_polygons, blocked_boxes):
        """Xác minh tại chỗ cho xe đứng yên: còn trên bàn -> giữ nguyên ID vô thời hạn."""
        last_bbox = track.get("bbox")
        if frame is None or last_bbox is None:
            return None
        base = track.get("visual_bbox") or last_bbox
        pad = max(14, int(0.25 * _bbox_diag(base)))
        hit = self._match_template_patch(track, frame, base, pad)
        if hit is None:
            return None
        max_val, cand_box = hit
        if max_val < VISUAL_STATIC_MIN_SCORE:
            return None
        if frame_size is not None:
            fw, fh = int(frame_size[0]), int(frame_size[1])
            bw, bh = cand_box[2] - cand_box[0], cand_box[3] - cand_box[1]
            cx1 = max(0, min(fw - max(1, bw), cand_box[0]))
            cy1 = max(0, min(fh - max(1, bh), cand_box[1]))
            cand_box = [cx1, cy1, min(fw, cx1 + bw), min(fh, cy1 + bh)]
        if _box_iou(cand_box, last_bbox) < VISUAL_STATIC_MIN_IOU:
            return None
        if any(_box_iou(cand_box, b) >= VISUAL_TRACK_MAX_IOU_ACTIVE for b in blocked_boxes):
            return None
        if roi_polygons and not _box_in_polygons(cand_box, roi_polygons):
            return None
        track_app = track.get("appearance")
        if track_app is not None:
            cand_app = self._extract_appearance(frame, cand_box)
            if cand_app is not None and _appearance_distance(track_app, cand_app) > VISUAL_STATIC_MAX_APPEARANCE_DIST:
                return None
        ground_point = [(cand_box[0] + cand_box[2]) // 2, cand_box[3]]
        track["static_locked"] = True
        track["static_confirmed_ms"] = now_ms
        track["static_miss_count"] = 0
        track["last_alive_frame"] = self._frame
        track["visual_bbox"] = cand_box
        track["visual_point"] = ground_point
        track["visual_ms"] = now_ms
        track["velocity"] = (0.0, 0.0)
        return cand_box, ground_point

    def _visual_track_step(self, track, frame, now_ms: int, frame_size, roi_polygons, blocked_boxes):
        """Bám nhanh theo mẫu ảnh xám khi YOLO rớt detection do motion blur."""
        tpl_pack = track.get("template")
        last_bbox = track.get("bbox")
        if frame is None or tpl_pack is None or last_bbox is None:
            return None
        base = track.get("visual_bbox") or track.get("coast_bbox") or last_bbox
        prev_ms = track.get("visual_ms") or track.get("coast_ms") or track.get("last_ms", now_ms)
        dt_step = max(0.0, min(float(now_ms - prev_ms), 350.0))
        vx, vy = track["velocity"]
        speed = math.hypot(vx, vy)
        bw, bh = max(1, int(base[2] - base[0])), max(1, int(base[3] - base[1]))
        diag = _bbox_diag(base)
        pred_box = [
            base[0] + round(vx * dt_step),
            base[1] + round(vy * dt_step),
            base[0] + round(vx * dt_step) + bw,
            base[1] + round(vy * dt_step) + bh,
        ]
        pad = min(200, max(115, int(1.3 * diag + 0.8 * speed * min(dt_step, 300.0))))
        hit = self._match_template_patch(track, frame, pred_box, pad)
        if hit is None:
            return None
        max_val, cand_box = hit
        if max_val < VISUAL_TRACK_MIN_SCORE:
            return None
        if frame_size is not None:
            fw, fh = int(frame_size[0]), int(frame_size[1])
            cand_x1 = max(0, min(fw - bw, cand_box[0]))
            cand_y1 = max(0, min(fh - bh, cand_box[1]))
            cand_box = [int(cand_x1), int(cand_y1), int(min(fw, cand_x1 + bw)), int(min(fh, cand_y1 + bh))]
        if any(_box_iou(cand_box, b) >= VISUAL_TRACK_MAX_IOU_ACTIVE for b in blocked_boxes):
            return None
        if roi_polygons and not _box_in_polygons(cand_box, roi_polygons):
            return None
        track_app = track.get("appearance")
        if track_app is not None:
            cand_app = self._extract_appearance(frame, cand_box)
            if cand_app is not None and _appearance_distance(track_app, cand_app) > VISUAL_TRACK_MAX_APPEARANCE_DIST:
                return None
        ground_point = [(cand_box[0] + cand_box[2]) // 2, cand_box[3]]
        base_gp = [(base[0] + base[2]) // 2, base[3]]
        step_dx, step_dy = ground_point[0] - base_gp[0], ground_point[1] - base_gp[1]
        step_dist = math.hypot(step_dx, step_dy)
        if speed >= 0.12 and step_dist > 1.2 * diag:
            cos_dir = (step_dx * vx + step_dy * vy) / (step_dist * speed)
            if cos_dir < 0.20:
                return None
        prev_gp = track.get("visual_point") or track.get("last_point")
        if prev_gp is not None and dt_step >= MIN_VELOCITY_DT_MS:
            raw_vx = (ground_point[0] - prev_gp[0]) / dt_step
            raw_vy = (ground_point[1] - prev_gp[1]) / dt_step
            mag = (raw_vx ** 2 + raw_vy ** 2) ** 0.5
            if mag > MAX_VELOCITY_PX_PER_MS:
                raw_vx *= MAX_VELOCITY_PX_PER_MS / mag
                raw_vy *= MAX_VELOCITY_PX_PER_MS / mag
            track["velocity"] = (
                vx + VELOCITY_EMA_ALPHA * (raw_vx - vx),
                vy + VELOCITY_EMA_ALPHA * (raw_vy - vy),
            )
            track["vel_ms"] = now_ms
            track["vel_point"] = ground_point
        track["visual_bbox"] = cand_box
        track["visual_point"] = ground_point
        track["visual_ms"] = now_ms
        return cand_box, ground_point, track["velocity"]

    @staticmethod
    def _kinematic_coast_box(track, last_bbox, last_ms: int, now_ms: int, missed: int,
                             frame_size, roi_polygons) -> tuple[list[int], list[int]] | None:
        prev_coast_ms = track.get("coast_ms", last_ms)
        dt_step = max(0.0, min(float(now_ms - prev_coast_ms), 250.0))
        decay = COAST_VELOCITY_DECAY ** missed
        dx = round(track["velocity"][0] * decay * dt_step)
        dy = round(track["velocity"][1] * decay * dt_step)
        base = track.get("coast_bbox") or track.get("visual_bbox") or last_bbox
        bx1, by1, bx2, by2 = base[0] + dx, base[1] + dy, base[2] + dx, base[3] + dy
        if frame_size is not None:
            fw, fh = int(frame_size[0]), int(frame_size[1])
            bw, bh = bx2 - bx1, by2 - by1
            bx1 = max(0, min(fw - max(1, bw), bx1))
            by1 = max(0, min(fh - max(1, bh), by1))
            bx2 = min(fw, bx1 + bw)
            by2 = min(fh, by1 + bh)
            if bx2 <= bx1 or by2 <= by1:
                return None
        proj_box = [int(bx1), int(by1), int(bx2), int(by2)]
        if roi_polygons and not _box_in_polygons(proj_box, roi_polygons):
            return None
        track["coast_bbox"] = proj_box
        track["coast_ms"] = now_ms
        return proj_box, [(proj_box[0] + proj_box[2]) // 2, proj_box[3]]

    @staticmethod
    def _coasted_entry(stable_id: int, vehicle_label: str, bbox: list[int], ground_point: list[int],
                       track: dict, vel_xy: list[float], visual_tracked: bool,
                       static_locked: bool = False) -> dict:
        return {
            "track_id": stable_id,
            "track_source": "yolo",
            "vehicle_type": vehicle_label,
            "class_confidence": 0.0,
            "bbox_xyxy": bbox,
            "ground_point_xy": ground_point,
            "trajectory_xy": list(track["trajectory"]),
            "velocity_px_per_ms": vel_xy,
            "visual_tracked": visual_tracked,
            "static_locked": static_locked,
            "confirmed": True,
            "observation_kind": "prediction",
        }

    def coasted_tracks(self, now_ms: int, frame_size=None, roi_polygons=None,
                       frame=None, active_boxes=None) -> list[dict]:
        """Giữ khung & nhãn cố định cho track đã xác nhận: ưu tiên khóa vĩnh viễn xe đứng yên trước."""
        coasted = []
        blocked = list(active_boxes or [])
        handled: set[int] = set()

        # Tầng A: Xe đứng yên — xác minh tại chỗ để giữ ID vô thời hạn khi xe vẫn còn trên sa bàn.
        for stable_id, track in self._tracks.items():
            if track["last_seen"] == self._frame or track["age"] < self.min_frames:
                continue
            last_bbox = track.get("bbox")
            last_ms = track.get("last_ms")
            if last_bbox is None or last_ms is None:
                continue
            speed = math.hypot(track["velocity"][0], track["velocity"][1])
            if not (speed < COAST_STATIC_SPEED or track.get("static_locked", False)):
                continue
            handled.add(stable_id)
            vehicle_label = track.get("locked_class") or track["classes"].most_common(1)[0][0]
            if frame is not None:
                static_hit = self._visual_static_verify(track, frame, now_ms, frame_size, roi_polygons, blocked)
                if static_hit is not None:
                    cand_box, ground_point = static_hit
                    blocked.append(cand_box)
                    coasted.append(self._coasted_entry(
                        stable_id, vehicle_label, cand_box, ground_point,
                        track, [0.0, 0.0], visual_tracked=True, static_locked=True,
                    ))
                    continue
                track["static_miss_count"] = track.get("static_miss_count", 0) + 1
                track["static_locked"] = False
                eff_last_ms = self._effective_last_ms(track) or last_ms
                eff_gap_ms = now_ms - eff_last_ms
                if not 0 < eff_gap_ms <= self.coast_static_ms:
                    continue
            else:
                if not 0 < (now_ms - last_ms) <= self.coast_static_ms:
                    continue
            missed = track.get("missed_frames", 0) + 1
            track["missed_frames"] = missed
            kin = self._kinematic_coast_box(track, last_bbox, last_ms, now_ms, missed, frame_size, roi_polygons)
            if kin is None:
                continue
            proj_box, ground_point = kin
            blocked.append(proj_box)
            coasted.append(self._coasted_entry(
                stable_id, vehicle_label, proj_box, ground_point,
                track, [0.0, 0.0], visual_tracked=False, static_locked=False,
            ))

        # Tầng B: Xe đang chạy — bám theo mẫu ảnh xám (tránh toàn bộ box active + static ở Tầng A).
        for stable_id, track in self._tracks.items():
            if stable_id in handled or track["last_seen"] == self._frame or track["age"] < self.min_frames:
                continue
            last_bbox = track.get("bbox")
            last_ms = track.get("last_ms")
            if last_bbox is None or last_ms is None:
                continue
            gap_ms = now_ms - last_ms
            if not 0 < gap_ms <= self.coast_moving_ms:
                continue
            missed = track.get("missed_frames", 0) + 1
            track["missed_frames"] = missed
            vehicle_label = track.get("locked_class") or track["classes"].most_common(1)[0][0]
            visual_hit = self._visual_track_step(
                track, frame, now_ms, frame_size, roi_polygons, blocked,
            ) if frame is not None else None
            if visual_hit is not None:
                cand_box, ground_point, vel = visual_hit
                blocked.append(cand_box)
                coasted.append(self._coasted_entry(
                    stable_id, vehicle_label, cand_box, ground_point,
                    track, [round(float(vel[0]), 4), round(float(vel[1]), 4)],
                    visual_tracked=True, static_locked=False,
                ))
                continue
            kin = self._kinematic_coast_box(track, last_bbox, last_ms, now_ms, missed, frame_size, roi_polygons)
            if kin is None:
                continue
            proj_box, ground_point = kin
            coasted.append(self._coasted_entry(
                stable_id, vehicle_label, proj_box, ground_point,
                track, [0.0, 0.0], visual_tracked=False, static_locked=False,
            ))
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
                "template": self._extract_template(frame, bbox),
                "stable": None,
                "bridged": False,
                "hidden_tentative": bool(detection.get("hidden_tentative", False)),
                # Không có toạ độ thì không thể ghép: giữ nguyên trạng thái untracked.
                "skip": bbox is None and point is None,
            })
        claimed: set[int] = set()
        if direct_tracking:
            self._match_direct(entries, now_ms, claimed, frame=frame)
        else:
            self._match_known_ids(entries, now_ms, claimed)
            if allow_stitch:
                self._match_new_ids(entries, now_ms, claimed, frame=frame)
                self._match_missing_ids(entries, now_ms, claimed, frame=frame)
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
                entry["bbox"], now_ms, entry["appearance"], entry["template"],
                hidden_tentative=entry["hidden_tentative"],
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
