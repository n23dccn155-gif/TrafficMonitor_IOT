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

__all__ = [
    "TrackFilter", "box_to_frame", "box_in_roi", "point_in_roi", "roi_rect", "scene_polygons",
    "yolo_input_size", "adaptive_imgsz", "MAX_SIDE", "ROI_MARGIN", "MIN_ROI_SIDE",
    "MIN_IMGSZ", "MAX_CPU_IMGSZ", "MAX_IMGSZ", "MIN_TRACK_FRAMES", "SMOOTH_POINTS",
    "LIVE_SMOOTH_ALPHA", "NEW_TRACK_CONF", "COAST_MOVING_MS", "COAST_STATIC_MS",
    "TRAJECTORY_POINTS", "FORGET_AFTER_FRAMES", "STITCH_MAX_GAP_MS", "STITCH_MIN_PX",
    "MIN_VELOCITY_DT_MS", "VELOCITY_EMA_ALPHA", "MAX_VELOCITY_PX_PER_MS",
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


def box_in_roi(bbox, polygons) -> bool:
    """Xe hợp lệ khi điểm đáy hoặc tâm thân nằm trong vùng đường/nút giao (hiện ngay ở mép đường)."""
    if not polygons:
        return True
    cx = (bbox[0] + bbox[2]) // 2
    cy = (bbox[1] + bbox[3]) // 2
    by = bbox[3]
    return point_in_roi([cx, by], polygons) or point_in_roi([cx, cy], polygons)


def adaptive_imgsz(width: int, height: int, max_side: int = MAX_IMGSZ) -> int:
    """Kích thước ảnh vào model theo ROI thực tế: 640..960, bội số của 32.

    ROI nhỏ (640x480) không bị phóng lên 960 gây chậm CPU, còn ROI lớn/ảnh sa bàn
    vẫn giữ đủ độ nét cho xe mô hình.
    """
    longest = max(1, int(width), int(height))
    rounded = ((longest + IMGSZ_MULTIPLE - 1) // IMGSZ_MULTIPLE) * IMGSZ_MULTIPLE
    return max(MIN_IMGSZ, min(int(max_side), rounded))
