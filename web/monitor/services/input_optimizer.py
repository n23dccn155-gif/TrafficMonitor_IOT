"""Làm sạch đầu vào camera trực tiếp trước khi đưa vào YOLO và Rule Engine.

- Cắt khung theo vùng quan tâm (ROI) lấy từ cấu hình cảnh: xe trong vùng được
  nhiều điểm ảnh hơn ở cùng kích thước ảnh vào model.
- Đổi toạ độ box từ ảnh đã cắt/thu nhỏ về pixel của frame gốc.
- Chọn kích thước ảnh vào model theo kích thước ROI thực tế để không chậm vô ích.
- Lọc track: chỉ track đủ tuổi mới được xét luật; nhãn lớp lấy theo đa số;
  điểm chân xe được làm mượt để một box giật không tạo vi phạm giả.

``TrackFilter`` và các hằng số của nó nằm trong
``src.traffic_monitor.track_stabilizer`` để pipeline MP4 dùng chung.
"""
from __future__ import annotations

from collections import deque
import math
import cv2
import numpy as np

from src.traffic_monitor.track_stabilizer import (
    COAST_MOVING_MS, COAST_STATIC_MS, FORGET_AFTER_FRAMES, LIVE_SMOOTH_ALPHA,
    MAX_VELOCITY_PX_PER_MS, MIN_TRACK_FRAMES, MIN_VELOCITY_DT_MS, NEW_TRACK_CONF,
    SMOOTH_POINTS, STITCH_MAX_GAP_MS, STITCH_MIN_PX, TRAJECTORY_POINTS,
    VELOCITY_EMA_ALPHA, TrackFilter,
)
from src.traffic_monitor.traffic_rules.geometry import point_in_polygon, scale_point

MAX_SIDE = 960          # cạnh dài nhất của ảnh vào YOLO (khớp imgsz)
ROI_MARGIN = 0.08       # lề thêm quanh ROI, theo tỉ lệ kích thước ROI
MIN_ROI_SIDE = 32
MIN_IMGSZ = 640         # imgsz nhỏ nhất trên CPU: giữ độ tin cậy cho xe nhỏ
MAX_CPU_IMGSZ = 800     # trần CPU: nhanh gấp ~1.8x so với 960 và bắt tốt trên ảnh sa bàn
MAX_IMGSZ = 960         # imgsz lớn nhất: ảnh sa bàn/HD vẫn đủ nét
IMGSZ_MULTIPLE = 32

VEHICLE_CLASSES = (2, 3, 5, 7)
TABLETOP_PROXY_CLASSES = (28, 64, 65, 67)  # suitcase, mouse, remote, cell phone
LIVE_DETECT_CLASSES = sorted((*VEHICLE_CLASSES, *TABLETOP_PROXY_CLASSES))
PROXY_MIN_CONF = 0.14
PROXY_MIN_AREA_RATIO = 0.0015
PROXY_MAX_AREA_RATIO = 0.035
PROXY_MAX_ASPECT_RATIO = 2.8
LIVE_NEW_TRACK_CONF = 0.13

VETO_MIN_CONF = 0.28
PERSON_VETO_CONF = 0.35
PERSON_LARGE_VETO_CONF = 0.26
PERSON_LARGE_MIN_AREA_RATIO = 0.012

CAR_CROP_MIN_INNER_STD = 24.0
CAR_CROP_MIN_INNER_EDGE = 0.14
CAR_CROP_MAX_INNER_SKIN = 0.38

__all__ = [
    "TrackFilter", "TabletopRoadDetector", "ReferenceCarScale", "box_to_frame", "box_in_roi",
    "point_in_roi", "roi_rect", "scene_polygons", "yolo_input_size", "adaptive_imgsz",
    "is_usable_tabletop_proxy_box", "is_non_vehicle_veto_box", "is_car_like_crop",
    "MAX_SIDE", "ROI_MARGIN", "MIN_ROI_SIDE", "MIN_IMGSZ", "MAX_CPU_IMGSZ", "MAX_IMGSZ",
    "MIN_TRACK_FRAMES", "SMOOTH_POINTS", "LIVE_SMOOTH_ALPHA", "NEW_TRACK_CONF",
    "LIVE_NEW_TRACK_CONF", "COAST_MOVING_MS", "COAST_STATIC_MS", "TRAJECTORY_POINTS",
    "FORGET_AFTER_FRAMES", "STITCH_MAX_GAP_MS", "STITCH_MIN_PX", "MIN_VELOCITY_DT_MS",
    "VELOCITY_EMA_ALPHA", "MAX_VELOCITY_PX_PER_MS", "VEHICLE_CLASSES", "TABLETOP_PROXY_CLASSES",
    "LIVE_DETECT_CLASSES", "VETO_MIN_CONF",
]


def scene_polygons(scene, frame_size) -> list[list[list[int]]]:
    """Các vùng hướng và vùng nút giao, đổi từ toạ độ cảnh sang pixel frame."""
    polygons = [region.polygon for road in scene.roads.values() for region in road.direction_regions]
    polygons.append(scene.intersection_polygon)
    return [
        [scale_point(p, scene.reference_size, frame_size) for p in polygon]
        for polygon in polygons if len(polygon) >= 3
    ]


def roi_rect(polygons, frame_size, margin: float = ROI_MARGIN) -> tuple[int, int, int, int]:
    """Hình chữ nhật bao các vùng (kèm lề), kẹp trong frame; không có vùng thì lấy cả frame."""
    width, height = frame_size
    if not polygons:
        return 0, 0, width, height
    xs = [p[0] for polygon in polygons for p in polygon]
    ys = [p[1] for polygon in polygons for p in polygon]
    pad_x = int((max(xs) - min(xs)) * margin)
    pad_y = int((max(ys) - min(ys)) * margin)
    x1, y1 = max(0, min(xs) - pad_x), max(0, min(ys) - pad_y)
    x2, y2 = min(width, max(xs) + pad_x), min(height, max(ys) + pad_y)
    if x2 - x1 < MIN_ROI_SIDE or y2 - y1 < MIN_ROI_SIDE:
        return 0, 0, width, height
    return x1, y1, x2, y2


def yolo_input_size(crop_width: int, crop_height: int, max_side: int = MAX_SIDE) -> tuple[int, int]:
    """Thu nhỏ một lần, giữ tỉ lệ; không phóng to ảnh nhỏ."""
    scale = min(1.0, max_side / max(1, crop_width, crop_height))
    return max(2, round(crop_width * scale)), max(2, round(crop_height * scale))


def box_to_frame(box, yolo_size, rect) -> list[int]:
    """Box trong ảnh vào YOLO -> box trong frame gốc (bù tỉ lệ và độ lệch của ROI)."""
    x0, y0, x1, y1 = rect
    scale_x = (x1 - x0) / yolo_size[0]
    scale_y = (y1 - y0) / yolo_size[1]
    return [
        int(round(box[0] * scale_x)) + x0, int(round(box[1] * scale_y)) + y0,
        int(round(box[2] * scale_x)) + x0, int(round(box[3] * scale_y)) + y0,
    ]


def point_in_roi(point, polygons) -> bool:
    return not polygons or any(point_in_polygon(point, polygon) for polygon in polygons)


def is_usable_tabletop_proxy_box(bbox: list[int], frame_width: int, frame_height: int, conf: float) -> bool:
    """Lọc chặt lớp proxy (cell phone/suitcase/mouse/remote) để chỉ nhận xe mô hình nhỏ gọn."""
    if conf < PROXY_MIN_CONF or frame_width <= 0 or frame_height <= 0:
        return False
    x1, y1, x2, y2 = bbox
    if x1 < 0 or y1 < 0 or x2 > frame_width or y2 > frame_height:
        return False
    bw, bh = x2 - x1, y2 - y1
    if bw <= 0 or bh <= 0:
        return False
    area_ratio = (bw * bh) / (frame_width * frame_height)
    aspect = max(bw / bh, bh / bw)
    return PROXY_MIN_AREA_RATIO <= area_ratio <= PROXY_MAX_AREA_RATIO and aspect <= PROXY_MAX_ASPECT_RATIO


def is_non_vehicle_veto_box(cls_id: int, conf: float, bbox: list[int], frame_w: int, frame_h: int) -> bool:
    """Xác định box thuộc 72 lớp phi-phương-tiện COCO đủ tin cậy để chặn nhận nhầm thành xe."""
    if cls_id in VEHICLE_CLASSES or cls_id in TABLETOP_PROXY_CLASSES:
        return False
    if frame_w <= 0 or frame_h <= 0 or not bbox or len(bbox) < 4:
        return False
    bw = max(0, bbox[2] - bbox[0])
    bh = max(0, bbox[3] - bbox[1])
    if bw <= 0 or bh <= 0:
        return False
    if cls_id == 0:  # person (tay/cánh tay/người)
        area_ratio = (bw * bh) / (frame_w * frame_h)
        return conf >= PERSON_VETO_CONF or (conf >= PERSON_LARGE_VETO_CONF and area_ratio >= PERSON_LARGE_MIN_AREA_RATIO)
    return conf >= VETO_MIN_CONF


def is_car_like_crop(frame, bbox: list[int]) -> bool:
    """Kiểm chứng cấu trúc lõi 70% bên trong box để loại bàn tay và vật phẳng trơn (điện thoại, cục tẩy, chuột)."""
    if frame is None or not bbox or len(bbox) < 4:
        return True
    fh, fw = frame.shape[:2]
    x1 = max(0, min(fw, int(round(bbox[0]))))
    y1 = max(0, min(fh, int(round(bbox[1]))))
    x2 = max(0, min(fw, int(round(bbox[2]))))
    y2 = max(0, min(fh, int(round(bbox[3]))))
    bw, bh = x2 - x1, y2 - y1
    if bw < 12 or bh < 12:
        return False
    mx, my = max(1, int(bw * 0.15)), max(1, int(bh * 0.15))
    cx1, cy1 = x1 + mx, y1 + my
    cx2, cy2 = max(cx1 + 2, x2 - mx), max(cy1 + 2, y2 - my)
    core = frame[cy1:cy2, cx1:cx2]
    if core.size == 0 or core.shape[0] < 4 or core.shape[1] < 4:
        return False
    longest = max(core.shape[:2])
    if longest > 96:
        scale = 96.0 / longest
        core = cv2.resize(
            core,
            (max(4, round(core.shape[1] * scale)), max(4, round(core.shape[0] * scale))),
            interpolation=cv2.INTER_AREA,
        )
    ycrcb = cv2.cvtColor(core, cv2.COLOR_BGR2YCrCb)
    hsv = cv2.cvtColor(core, cv2.COLOR_BGR2HSV)
    skin = (
        (ycrcb[..., 1] >= 135) & (ycrcb[..., 1] <= 173)
        & (ycrcb[..., 2] >= 80) & (ycrcb[..., 2] <= 125)
        & (hsv[..., 1] >= 25) & (hsv[..., 1] <= 160)
    )
    if float(np.mean(skin)) >= CAR_CROP_MAX_INNER_SKIN:
        return False
    gray = cv2.cvtColor(core, cv2.COLOR_BGR2GRAY)
    if float(np.std(gray)) < CAR_CROP_MIN_INNER_STD:
        return False
    edges = cv2.Canny(gray, 45, 130)
    if float(np.mean(edges > 0)) < CAR_CROP_MIN_INNER_EDGE:
        return False
    return True


class ReferenceCarScale:
    """Tự động hiệu chuẩn kích thước trung vị của xe trên sa bàn từ các box xe thật do YOLO xác nhận."""

    def __init__(self, maxlen: int = 30, min_samples: int = 3):
        self._areas: deque[float] = deque(maxlen=maxlen)
        self._diags: deque[float] = deque(maxlen=maxlen)
        self._min_samples = max(1, int(min_samples))

    def clear(self) -> None:
        self._areas.clear()
        self._diags.clear()

    def observe(self, bbox: list[int], frame_w: int, frame_h: int) -> None:
        if frame_w <= 0 or frame_h <= 0 or not bbox or len(bbox) < 4:
            return
        bw = max(0, bbox[2] - bbox[0])
        bh = max(0, bbox[3] - bbox[1])
        if bw <= 0 or bh <= 0:
            return
        self._areas.append((bw * bh) / (frame_w * frame_h))
        self._diags.append(math.hypot(bw, bh))

    def reference(self) -> tuple[float, float] | None:
        if len(self._areas) < self._min_samples:
            return None
        return float(np.median(self._areas)), float(np.median(self._diags))

    def matches(self, bbox: list[int], frame_w: int, frame_h: int) -> bool:
        ref = self.reference()
        if ref is None or frame_w <= 0 or frame_h <= 0:
            return True
        med_area, med_diag = ref
        bw = max(0, bbox[2] - bbox[0])
        bh = max(0, bbox[3] - bbox[1])
        area_ratio = (bw * bh) / (frame_w * frame_h)
        diag = math.hypot(bw, bh)
        min_area = max(0.0018, 0.35 * med_area)
        max_area = min(0.035, 2.2 * med_area)
        return (min_area <= area_ratio <= max_area) and (0.55 * med_diag <= diag <= 1.65 * med_diag)


def box_in_roi(bbox, polygons) -> bool:
    """Xe hợp lệ khi đáy, tâm hoặc các điểm 1/4 thân nằm trong vùng đường/nút giao."""
    if not polygons:
        return True
    x1, y1, x2, y2 = bbox
    cx = (x1 + x2) // 2
    cy = (y1 + y2) // 2
    bw = max(1, x2 - x1)
    bh = max(1, y2 - y1)
    sample_points = (
        [cx, y2],
        [cx, cy],
        [cx, y1 + bh // 4],
        [x1 + bw // 4, cy],
        [x2 - bw // 4, cy],
    )
    return any(point_in_roi(pt, polygons) for pt in sample_points)


def adaptive_imgsz(width: int, height: int, max_side: int = MAX_IMGSZ) -> int:
    """Kích thước ảnh vào model theo ROI thực tế: 640..960, bội số của 32.

    ROI nhỏ (640x480) không bị phóng lên 960 gây chậm CPU, còn ROI lớn/ảnh sa bàn
    vẫn giữ đủ độ nét cho xe mô hình.
    """
    longest = max(1, int(width), int(height))
    rounded = ((longest + IMGSZ_MULTIPLE - 1) // IMGSZ_MULTIPLE) * IMGSZ_MULTIPLE
    return max(MIN_IMGSZ, min(int(max_side), rounded))


class TabletopRoadDetector:
    """Bộ phát hiện bổ trợ vật thể trên mặt đường trắng sa bàn khi YOLO bỏ sót.

    Chỉ hoạt động khi nền đường đủ sáng (``median(V) >= 120``) và đã vẽ ROI đường,
    tự động che vùng YOLO đã bắt được trước khi tách contour để không trùng lặp
    và tự tách được 2 xe đứng gần nhau.
    """

    SURFACE_SCALE = 0.35
    SURFACE_MIN_ROAD_V = 120.0
    SURFACE_MIN_DIFF = 20.0
    SURFACE_MIN_AREA_RATIO = 0.0022
    SURFACE_MAX_AREA_RATIO = 0.025
    SURFACE_MAX_ASPECT = 2.8
    SURFACE_MIN_SHORT_SIDE_RATIO = 0.038
    SURFACE_MIN_SOLIDITY = 0.62
    SURFACE_BORDER_MARGIN_PX = 2

    def __init__(self):
        self._mask_cache: dict[tuple, tuple[int, int, np.ndarray]] = {}
        self._open_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
        self._close_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
        self._bg_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9))
        self._erode_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))

    def _get_road_mask(self, width: int, height: int, roi_polygons) -> tuple[int, int, np.ndarray]:
        poly_sig = tuple(tuple((int(p[0]), int(p[1])) for p in poly) for poly in roi_polygons)
        key = (width, height, poly_sig)
        cached = self._mask_cache.get(key)
        if cached is not None:
            return cached
        sw = max(16, round(width * self.SURFACE_SCALE))
        sh = max(16, round(height * self.SURFACE_SCALE))
        mask = np.zeros((sh, sw), np.uint8)
        for poly in roi_polygons:
            pts = np.array([[int(round(p[0] * sw / width)), int(round(p[1] * sh / height))] for p in poly], np.int32)
            cv2.fillPoly(mask, [pts], 255)
        eroded = cv2.erode(mask, self._erode_kernel)
        if len(self._mask_cache) >= 8:
            self._mask_cache.clear()
        self._mask_cache[key] = (sw, sh, eroded)
        return sw, sh, eroded

    def is_bright_road(self, frame, roi_polygons) -> bool:
        """Kiểm tra mặt đường trong ROI có phải giấy trắng sáng sa bàn hay không."""
        if frame is None or not roi_polygons:
            return False
        fh, fw = frame.shape[:2]
        if fw < 32 or fh < 32:
            return False
        sw, sh, eroded_mask = self._get_road_mask(fw, fh, roi_polygons)
        small = cv2.resize(frame, (sw, sh), interpolation=cv2.INTER_AREA)
        v_ch = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)[..., 2]
        road_pixels = v_ch[eroded_mask > 0]
        return road_pixels.size >= 100 and float(np.median(road_pixels)) >= self.SURFACE_MIN_ROAD_V

    def detect(self, frame, roi_polygons, exclude_boxes=None,
               reference_scale: tuple[float, float] | None = None) -> list[list[int]]:
        """Trả về danh sách box ``[x1, y1, x2, y2]`` theo pixel frame gốc."""
        if frame is None or not roi_polygons:
            return []
        fh, fw = frame.shape[:2]
        if fw < 32 or fh < 32:
            return []
        sw, sh, eroded_mask = self._get_road_mask(fw, fh, roi_polygons)
        small = cv2.resize(frame, (sw, sh), interpolation=cv2.INTER_AREA)
        hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
        h_ch, s_ch, v_ch = hsv[..., 0], hsv[..., 1], hsv[..., 2]

        road_pixels = v_ch[eroded_mask > 0]
        if road_pixels.size < 100 or float(np.median(road_pixels)) < self.SURFACE_MIN_ROAD_V:
            return []

        tiny = cv2.resize(v_ch, (max(8, sw // 4), max(8, sh // 4)), interpolation=cv2.INTER_AREA)
        bg_tiny = cv2.morphologyEx(tiny, cv2.MORPH_CLOSE, self._bg_kernel)
        bg_v = cv2.resize(bg_tiny, (sw, sh), interpolation=cv2.INTER_LINEAR).astype(np.float32)
        diff = bg_v - v_ch.astype(np.float32)

        yellow_tape = (h_ch >= 14) & (h_ch <= 40) & (s_ch >= 60) & (v_ch >= 95)
        led_glare = (v_ch >= 225) & (s_ch >= 55)
        fg = (
            ((diff >= self.SURFACE_MIN_DIFF) | ((s_ch >= 75) & (~led_glare) & (v_ch < 215)))
            & (eroded_mask > 0)
            & (~yellow_tape)
        )
        fg_u8 = fg.astype(np.uint8) * 255

        scale_x, scale_y = sw / fw, sh / fh
        for box in (exclude_boxes or ()):
            if not box or len(box) < 4:
                continue
            bx1 = max(0, min(sw, int(box[0] * scale_x) - 2))
            by1 = max(0, min(sh, int(box[1] * scale_y) - 2))
            bx2 = max(0, min(sw, int(box[2] * scale_x) + 2))
            by2 = max(0, min(sh, int(box[3] * scale_y) + 2))
            if bx2 > bx1 and by2 > by1:
                fg_u8[by1:by2, bx1:bx2] = 0

        fg_u8 = cv2.morphologyEx(fg_u8, cv2.MORPH_OPEN, self._open_kernel)
        fg_u8 = cv2.morphologyEx(fg_u8, cv2.MORPH_CLOSE, self._close_kernel)
        cnts, _ = cv2.findContours(fg_u8, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

        min_area_ratio = self.SURFACE_MIN_AREA_RATIO
        max_area_ratio = self.SURFACE_MAX_AREA_RATIO
        min_diag, max_diag = 0.0, float("inf")
        if reference_scale is not None:
            med_area, med_diag = reference_scale
            min_area_ratio = max(0.0018, 0.35 * med_area)
            max_area_ratio = min(self.SURFACE_MAX_AREA_RATIO, 2.2 * med_area)
            min_diag, max_diag = 0.55 * med_diag, 1.65 * med_diag

        min_area = min_area_ratio * sw * sh
        max_area = max_area_ratio * sw * sh
        min_short_px = self.SURFACE_MIN_SHORT_SIDE_RATIO * min(fw, fh)
        boxes: list[list[int]] = []
        for cnt in cnts:
            area = cv2.contourArea(cnt)
            if not (min_area <= area <= max_area):
                continue
            x, y, bw, bh = cv2.boundingRect(cnt)
            if bw <= 0 or bh <= 0:
                continue
            aspect = max(bw / bh, bh / bw)
            if aspect > self.SURFACE_MAX_ASPECT:
                continue
            hull_area = cv2.contourArea(cv2.convexHull(cnt))
            solidity = area / max(1.0, hull_area)
            if solidity < self.SURFACE_MIN_SOLIDITY:
                continue
            fx1 = max(0, min(fw, int(round(x / scale_x))))
            fy1 = max(0, min(fh, int(round(y / scale_y))))
            fx2 = max(0, min(fw, int(round((x + bw) / scale_x))))
            fy2 = max(0, min(fh, int(round((y + bh) / scale_y))))
            fbw, fbh = fx2 - fx1, fy2 - fy1
            if fbw <= 0 or fbh <= 0 or min(fbw, fbh) < min_short_px:
                continue
            fdiag = math.hypot(fbw, fbh)
            if not (min_diag <= fdiag <= max_diag):
                continue
            if (fx1 <= self.SURFACE_BORDER_MARGIN_PX or fy1 <= self.SURFACE_BORDER_MARGIN_PX
                    or fx2 >= fw - self.SURFACE_BORDER_MARGIN_PX or fy2 >= fh - self.SURFACE_BORDER_MARGIN_PX):
                continue
            cand = [fx1, fy1, fx2, fy2]
            if not box_in_roi(cand, roi_polygons):
                continue
            if not is_car_like_crop(frame, cand):
                continue
            boxes.append(cand)
        return boxes
