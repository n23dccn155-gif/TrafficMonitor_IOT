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

import cv2
import numpy as np

from src.traffic_monitor.track_stabilizer import (
    COAST_MOVING_MS, COAST_STATIC_MS, FORGET_AFTER_FRAMES, LIVE_SMOOTH_ALPHA,
    MAX_VELOCITY_PX_PER_MS, MIN_TRACK_FRAMES, MIN_VELOCITY_DT_MS, NEW_TRACK_CONF,
    SMOOTH_POINTS, STITCH_MAX_GAP_MS, STITCH_MIN_PX, TRAJECTORY_POINTS,
    VELOCITY_EMA_ALPHA, TrackFilter, _appearance_distance, _box_iou,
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
TABLETOP_PROXY_CLASSES: tuple[int, ...] = ()  # đã tắt ánh xạ mù suitcase/mouse/remote/cell phone -> car
LIVE_DETECT_CLASSES = list(VEHICLE_CLASSES)
PROXY_MIN_CONF = 0.14
PROXY_MIN_AREA_RATIO = 0.0015
PROXY_MAX_AREA_RATIO = 0.10
PROXY_MAX_ASPECT_RATIO = 4.5
LIVE_NEW_TRACK_CONF = 0.15

SURFACE_VERIFY_CONF = 0.15              # ngưỡng YOLO lớp xe thật để xác minh box đề xuất mặt đường
SURFACE_VERIFY_PREDICT_CONF = 0.12      # ngưỡng predict nội bộ khi quét crop để đọc cả lớp đối thủ
SURFACE_VERIFY_IMGSZ = 256              # kích thước crop gửi vào PyTorch YOLO (~8ms/crop trên CPU)
SURFACE_REJECT_NON_VEHICLE_CONF = 0.50  # nếu lớp không phải xe >= ngưỡng này và áp đảo -> từ chối
SURFACE_REJECT_NON_VEHICLE_RATIO = 2.0
SURFACE_MAX_CANDIDATES = 8
SURFACE_CACHE_TTL_MS = 1200
SURFACE_CACHE_MIN_IOU = 0.72
SURFACE_CACHE_MAX_APP_DIST = 0.22
SURFACE_POS_CACHE_MAX_HITS = 4

__all__ = [
    "TrackFilter", "TabletopRoadDetector", "SurfaceVehicleVerifier",
    "box_to_frame", "box_in_roi", "point_in_roi",
    "roi_rect", "scene_polygons", "yolo_input_size", "adaptive_imgsz",
    "is_usable_tabletop_proxy_box", "MAX_SIDE", "ROI_MARGIN", "MIN_ROI_SIDE",
    "MIN_IMGSZ", "MAX_CPU_IMGSZ", "MAX_IMGSZ", "MIN_TRACK_FRAMES", "SMOOTH_POINTS",
    "LIVE_SMOOTH_ALPHA", "NEW_TRACK_CONF", "LIVE_NEW_TRACK_CONF", "COAST_MOVING_MS",
    "COAST_STATIC_MS", "TRAJECTORY_POINTS", "FORGET_AFTER_FRAMES", "STITCH_MAX_GAP_MS",
    "STITCH_MIN_PX", "MIN_VELOCITY_DT_MS", "VELOCITY_EMA_ALPHA", "MAX_VELOCITY_PX_PER_MS",
    "VEHICLE_CLASSES", "TABLETOP_PROXY_CLASSES", "LIVE_DETECT_CLASSES",
    "SURFACE_VERIFY_CONF", "SURFACE_VERIFY_IMGSZ",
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
    """Bộ đề xuất vùng vật thể trên mặt đường trắng sa bàn khi YOLO toàn khung bỏ sót.

    Chỉ hoạt động khi nền đường đủ sáng (``median(V) >= 120``) và đã vẽ ROI đường.
    Các box đề xuất từ đây KHÔNG tự gán là xe mà phải qua ``SurfaceVehicleVerifier``
    xác minh bằng YOLO lớp xe thật để tránh nhận nhầm vật lạ, bóng tay hay quầng đèn LED.
    """

    SURFACE_SCALE = 0.35
    SURFACE_MIN_ROAD_V = 120.0
    SURFACE_MIN_DIFF = 20.0
    SURFACE_COLOR_MIN_DIFF = 8.0
    SURFACE_MIN_AREA_RATIO = 0.0014
    SURFACE_MAX_AREA_RATIO = 0.08
    SURFACE_MAX_ASPECT = 3.5
    SURFACE_MIN_SOLIDITY = 0.62
    SURFACE_BORDER_MARGIN_PX = 2

    def __init__(self):
        self._mask_cache: dict[tuple, tuple[int, int, np.ndarray]] = {}
        self._open_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
        self._close_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        self._halo_kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9))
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

    def detect(self, frame, roi_polygons, exclude_boxes=None) -> list[list[int]]:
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
        # Loại cả lõi chói lẫn quầng tán xạ xanh/đỏ của đèn LED chiếu lên mặt đường trắng.
        bright_led = (v_ch >= 230) & (s_ch >= 40)
        led_halo = cv2.dilate(bright_led.astype(np.uint8) * 255, self._halo_kernel) > 0
        # Vật thể có màu thật nằm trên đường trắng vẫn tối hơn nền đường (diff >= 8);
        # ánh sáng LED chiếu lên giấy trắng làm nền sáng lên (diff <= 5) -> bị loại.
        colored_fg = (s_ch >= 75) & (v_ch < 210) & (diff >= self.SURFACE_COLOR_MIN_DIFF) & (~led_halo)
        fg = (
            ((diff >= self.SURFACE_MIN_DIFF) | colored_fg)
            & (eroded_mask > 0)
            & (~yellow_tape)
            & (~led_halo)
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

        min_area = self.SURFACE_MIN_AREA_RATIO * sw * sh
        max_area = self.SURFACE_MAX_AREA_RATIO * sw * sh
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
            if fx2 <= fx1 or fy2 <= fy1:
                continue
            if (fx1 <= self.SURFACE_BORDER_MARGIN_PX or fy1 <= self.SURFACE_BORDER_MARGIN_PX
                    or fx2 >= fw - self.SURFACE_BORDER_MARGIN_PX or fy2 >= fh - self.SURFACE_BORDER_MARGIN_PX):
                continue
            cand = [fx1, fy1, fx2, fy2]
            if not box_in_roi(cand, roi_polygons):
                continue
            boxes.append(cand)
        return boxes


_DEFAULT_VEHICLE_NAMES = {2: "car", 3: "motorcycle", 5: "bus", 7: "truck"}


class SurfaceVehicleVerifier:
    """Xác minh box đề xuất từ ``TabletopRoadDetector`` bằng YOLO chỉ với lớp xe thật.

    Không bao giờ tự gán vật thể bất kỳ trên đường là ``car``. Mỗi ứng viên được cắt kèm
    lề và xoay về phương ngang (``0°/180°`` hoặc ``90°/270°``, cả 4 hướng nếu gần vuông)
    để YOLO (COCO) nhận đúng xe mô hình đặt dọc/chéo trên sa bàn, đồng thời loại bỏ nếu
    không có lớp xe thật đạt ngưỡng hoặc bị lớp không phải xe áp đảo mạnh.
    """

    def __init__(
        self,
        min_conf: float = SURFACE_VERIFY_CONF,
        predict_conf: float = SURFACE_VERIFY_PREDICT_CONF,
        imgsz: int = SURFACE_VERIFY_IMGSZ,
        reject_non_vehicle_conf: float = SURFACE_REJECT_NON_VEHICLE_CONF,
        reject_non_vehicle_ratio: float = SURFACE_REJECT_NON_VEHICLE_RATIO,
        max_candidates: int = SURFACE_MAX_CANDIDATES,
        cache_ttl_ms: int = SURFACE_CACHE_TTL_MS,
    ):
        self.min_conf = float(min_conf)
        self.predict_conf = float(predict_conf)
        self.imgsz = int(imgsz)
        self.reject_non_vehicle_conf = float(reject_non_vehicle_conf)
        self.reject_non_vehicle_ratio = float(reject_non_vehicle_ratio)
        self.max_candidates = max(1, int(max_candidates))
        self.cache_ttl_ms = int(cache_ttl_ms)
        self._cache: list[dict] = []
        self._app_extractor = TrackFilter(min_frames=1)

    def clear(self) -> None:
        self._cache.clear()

    def _prune_cache(self, now_ms: int) -> None:
        self._cache = [
            entry for entry in self._cache
            if 0 <= (now_ms - entry["ts_ms"]) <= self.cache_ttl_ms
        ]

    def _lookup_cache(self, bbox: list[int], appearance, now_ms: int):
        """Trả về ``dict`` (đã xác minh là xe), ``False`` (đã từ chối), hoặc ``None`` (chưa có cache)."""
        for entry in self._cache:
            if _box_iou(bbox, entry["bbox"]) < SURFACE_CACHE_MIN_IOU:
                continue
            cached_app = entry["appearance"]
            if appearance is not None and cached_app is not None:
                if _appearance_distance(appearance, cached_app) > SURFACE_CACHE_MAX_APP_DIST:
                    continue
            if entry["result"] is None:
                return False
            if entry["hits"] >= SURFACE_POS_CACHE_MAX_HITS:
                return None
            entry["hits"] += 1
            cached = dict(entry["result"])
            cached["bbox_xyxy"] = list(bbox)
            cached["point"] = [(bbox[0] + bbox[2]) // 2, bbox[3]]
            return cached
        return None

    def _store_cache(self, bbox: list[int], appearance, now_ms: int, result: dict | None) -> None:
        self._cache = [
            entry for entry in self._cache
            if _box_iou(bbox, entry["bbox"]) < SURFACE_CACHE_MIN_IOU
        ]
        if len(self._cache) >= 32:
            self._cache.pop(0)
        self._cache.append({
            "bbox": list(bbox),
            "appearance": appearance,
            "ts_ms": now_ms,
            "result": dict(result) if result is not None else None,
            "hits": 0,
        })

    @staticmethod
    def _build_views(frame, bbox: list[int]) -> list[np.ndarray]:
        fh, fw = frame.shape[:2]
        x1, y1, x2, y2 = bbox
        bw, bh = max(1, x2 - x1), max(1, y2 - y1)
        pad = max(20, int(0.42 * max(bw, bh)))
        cx1, cy1 = max(0, x1 - pad), max(0, y1 - pad)
        cx2, cy2 = min(fw, x2 + pad), min(fh, y2 + pad)
        crop = frame[cy1:cy2, cx1:cx2]
        if crop.size == 0 or crop.shape[0] < 8 or crop.shape[1] < 8:
            return []
        ratio = max(bw / bh, bh / bw)
        if ratio < 1.35:
            return [
                crop,
                cv2.rotate(crop, cv2.ROTATE_90_CLOCKWISE),
                cv2.rotate(crop, cv2.ROTATE_180),
                cv2.rotate(crop, cv2.ROTATE_90_COUNTERCLOCKWISE),
            ]
        if bh > bw:
            return [
                cv2.rotate(crop, cv2.ROTATE_90_COUNTERCLOCKWISE),
                cv2.rotate(crop, cv2.ROTATE_90_CLOCKWISE),
            ]
        return [crop, cv2.rotate(crop, cv2.ROTATE_180)]

    @staticmethod
    def _score_view(result, view_shape: tuple[int, int]) -> tuple[str | None, float, float]:
        boxes = getattr(result, "boxes", None)
        if not boxes:
            return None, 0.0, 0.0
        ch, cw = view_shape
        view_area = max(1.0, float(cw * ch))
        names = getattr(result, "names", None) or _DEFAULT_VEHICLE_NAMES
        best_veh_name: str | None = None
        best_veh_conf = 0.0
        best_non_veh_conf = 0.0
        for box in boxes:
            bx1, by1, bx2, by2 = box.xyxy[0].tolist()
            bw = max(0.0, float(bx2) - float(bx1))
            bh = max(0.0, float(by2) - float(by1))
            if (bw * bh) / view_area < 0.06:
                continue
            bcx = (float(bx1) + float(bx2)) / 2.0
            bcy = (float(by1) + float(by2)) / 2.0
            if not (0.20 * cw <= bcx <= 0.80 * cw and 0.20 * ch <= bcy <= 0.80 * ch):
                continue
            cls_id = int(box.cls.item())
            conf = float(box.conf.item())
            if cls_id in VEHICLE_CLASSES:
                if conf > best_veh_conf:
                    best_veh_conf = conf
                    best_veh_name = names.get(cls_id, _DEFAULT_VEHICLE_NAMES.get(cls_id, "car"))
            elif conf > best_non_veh_conf:
                best_non_veh_conf = conf
        return best_veh_name, best_veh_conf, best_non_veh_conf

    def _run_predict(self, model, device, model_backend: str, views: list[np.ndarray]):
        use_imgsz = 640 if model_backend == "onnx" else self.imgsz
        if model_backend == "onnx":
            outputs = []
            for view in views:
                res = model.predict(
                    view, conf=self.predict_conf, imgsz=use_imgsz,
                    agnostic_nms=False, device=device, verbose=False,
                )
                outputs.append(res[0] if res else None)
            return outputs
        try:
            return model.predict(
                views, conf=self.predict_conf, imgsz=use_imgsz,
                agnostic_nms=False, device=device, verbose=False,
            )
        except (TypeError, AttributeError):
            outputs = []
            for view in views:
                res = model.predict(
                    view, conf=self.predict_conf, imgsz=use_imgsz,
                    agnostic_nms=False, device=device, verbose=False,
                )
                outputs.append(res[0] if res else None)
            return outputs

    def verify(
        self,
        model,
        device,
        model_backend: str,
        frame,
        candidate_boxes: list[list[int]],
        now_ms: int,
        lock=None,
        stop_event=None,
    ) -> list[dict]:
        """Trả về danh sách detection đã được YOLO xác minh là lớp xe thật."""
        if frame is None or not candidate_boxes or model is None or not callable(getattr(model, "predict", None)):
            return []
        self._prune_cache(now_ms)

        verified: list[dict] = []
        uncached: list[tuple[list[int], dict | None, list[np.ndarray]]] = []
        for sbox in candidate_boxes[: self.max_candidates]:
            appearance = self._app_extractor._extract_appearance(frame, sbox)
            cached = self._lookup_cache(sbox, appearance, now_ms)
            if cached is False:
                continue
            if isinstance(cached, dict):
                verified.append(cached)
                continue
            views = self._build_views(frame, sbox)
            if views:
                uncached.append((sbox, appearance, views))

        if not uncached:
            return verified

        flat_views: list[np.ndarray] = []
        view_owner: list[tuple[int, tuple[int, int]]] = []
        for idx, (_, _, views) in enumerate(uncached):
            for view in views:
                flat_views.append(view)
                view_owner.append((idx, (view.shape[0], view.shape[1])))

        if stop_event is not None and stop_event.is_set():
            return verified
        if lock is not None:
            with lock:
                if stop_event is not None and stop_event.is_set():
                    return verified
                results = self._run_predict(model, device, model_backend, flat_views)
        else:
            results = self._run_predict(model, device, model_backend, flat_views)

        scores: dict[int, list[tuple[str | None, float, float]]] = {}
        for (owner_idx, vshape), res in zip(view_owner, results or ()):
            if res is None:
                continue
            scores.setdefault(owner_idx, []).append(self._score_view(res, vshape))

        for idx, (sbox, appearance, _) in enumerate(uncached):
            best_veh_name: str | None = None
            best_veh_conf = 0.0
            best_non_veh_conf = 0.0
            for vname, vconf, nvconf in scores.get(idx, ()):
                if vconf > best_veh_conf:
                    best_veh_conf = vconf
                    best_veh_name = vname
                if nvconf > best_non_veh_conf:
                    best_non_veh_conf = nvconf

            dominated_by_non_vehicle = (
                best_non_veh_conf >= self.reject_non_vehicle_conf
                and best_non_veh_conf >= self.reject_non_vehicle_ratio * best_veh_conf
            )
            if best_veh_name is not None and best_veh_conf >= self.min_conf and not dominated_by_non_vehicle:
                det = {
                    "raw_id": None,
                    "vehicle_type": best_veh_name,
                    "class_confidence": best_veh_conf,
                    "bbox_xyxy": list(sbox),
                    "point": [(sbox[0] + sbox[2]) // 2, sbox[3]],
                    "detector": "surface",
                }
                self._store_cache(sbox, appearance, now_ms, det)
                verified.append(det)
            else:
                self._store_cache(sbox, appearance, now_ms, None)
        return verified
