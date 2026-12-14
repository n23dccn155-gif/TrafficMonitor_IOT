from types import SimpleNamespace
import cv2
import numpy as np

from monitor.services.input_optimizer import (
    FORGET_AFTER_FRAMES, LIVE_NEW_TRACK_CONF, STITCH_MAX_GAP_MS, SurfaceVehicleVerifier,
    TabletopRoadDetector, TrackFilter, adaptive_imgsz, box_in_roi, box_to_frame,
    is_usable_tabletop_proxy_box, point_in_roi, roi_rect, scene_polygons, yolo_input_size,
)
from src.traffic_monitor.traffic_rules.schemas import SceneConfig


def _frame_with_boxes(boxes, size=(160, 320)):
    """Frame nền xám + các box màu, để kiểm tra đặc trưng ngoại hình HSV+V."""
    height, width = size
    frame = np.full((height, width, 3), 120, dtype=np.uint8)
    for (x1, y1, x2, y2), color in boxes:
        frame[y1:y2, x1:x2] = color
    return frame


def _scene(intersection=None):
    return SceneConfig.from_dict({
        "reference_size": [1000, 500],
        "roads": {"A": {"signal_group": "A", "direction_regions": [{
            "id": "A1", "polygon": [[400, 100], [600, 100], [600, 400], [400, 400]],
            "allowed_direction": [0, 1],
        }], "stop_lines": []}},
        "intersection_polygon": intersection or [],
    })


def test_scene_polygons_scale_reference_to_frame():
    polygons = scene_polygons(_scene(), [500, 250])
    assert polygons == [[[200, 50], [300, 50], [300, 200], [200, 200]]]


def test_roi_rect_adds_margin_and_clamps_to_frame():
    assert roi_rect([[[0, 0], [100, 0], [100, 50]]], [100, 50]) == (0, 0, 100, 50)
    assert roi_rect([[[200, 50], [300, 50], [300, 200]]], [500, 250], margin=0.1) == (190, 35, 310, 215)


def test_roi_rect_falls_back_to_full_frame():
    assert roi_rect([], [640, 480]) == (0, 0, 640, 480)
    assert roi_rect([[[10, 10], [20, 10], [20, 20]]], [640, 480]) == (0, 0, 640, 480)


def test_yolo_input_size_downscales_long_side_only():
    assert yolo_input_size(1920, 1080) == (960, 540)
    assert yolo_input_size(600, 1200) == (480, 960)
    assert yolo_input_size(400, 300) == (400, 300)


def test_yolo_input_size_handles_zero_dimensions():
    assert yolo_input_size(0, 0) == (2, 2)


def test_adaptive_imgsz_scales_with_roi_but_stays_in_640_960():
    assert adaptive_imgsz(640, 480) == 640      # ROI nhỏ: không phóng lên 960 gây chậm CPU
    assert adaptive_imgsz(700, 400) == 704      # làm tròn lên bội số 32
    assert adaptive_imgsz(1280, 720) == 960     # ảnh sa bàn/HD vẫn đủ nét
    assert adaptive_imgsz(1920, 1080) == 960
    assert adaptive_imgsz(0, 0) == 640


def test_box_to_frame_restores_scale_and_offset():
    # ROI 200x100 tại (100, 50) được thu còn 100x50.
    assert box_to_frame([10, 10, 20, 30], (100, 50), (100, 50, 300, 150)) == [120, 70, 140, 110]


def test_point_in_roi():
    square = [[0, 0], [10, 0], [10, 10], [0, 10]]
    assert point_in_roi([5, 5], [square])
    assert not point_in_roi([50, 5], [square])
    assert point_in_roi([50, 5], [])


def test_track_filter_confirms_after_min_frames_and_smooths():
    tracks = TrackFilter(min_frames=3, smooth_points=3)
    states = []
    for y, cls in ((0, "car"), (30, "truck"), (60, "car"), (90, "car")):
        tracks.next_frame()
        states.append(tracks.update(7, cls, [10, y]))
    assert [s["confirmed"] for s in states] == [False, False, True, True]
    assert states[1]["ground_point_xy"] == [10, 15]
    assert states[3]["ground_point_xy"] == [10, 60]
    assert states[3]["vehicle_type"] == "car"
    assert len(states[3]["trajectory_xy"]) == 4


def test_track_filter_spike_is_damped():
    tracks = TrackFilter(min_frames=1, smooth_points=3)
    for y in (100, 100, 100):
        tracks.next_frame()
        tracks.update(1, "car", [0, y])
    tracks.next_frame()
    assert tracks.update(1, "car", [0, 160])["ground_point_xy"] == [0, 120]


def test_track_filter_forgets_lost_tracks():
    tracks = TrackFilter()
    tracks.next_frame()
    tracks.update(1, "car", [0, 0])
    for _ in range(FORGET_AFTER_FRAMES + 50):
        tracks.next_frame()
    assert tracks.update(1, "car", [0, 0])["confirmed"] is False


def test_track_filter_stitches_new_bytetrack_id_near_lost_track():
    tracks = TrackFilter(min_frames=3, smooth_points=1)
    for frame, y in enumerate((100, 110, 120)):
        tracks.next_frame()
        state = tracks.update(5, "car", [50, y], [30, y - 20, 70, y], frame * 100)
    assert state["track_id"] == 5 and state["confirmed"]
    tracks.next_frame()  # ByteTrack loses the car for one frame
    tracks.next_frame()
    state = tracks.update(9, "car", [50, 150], [30, 130, 70, 150], 500)
    assert state["track_id"] == 5
    assert state["confirmed"] is True  # keeps its age: no new 3-frame wait
    assert state["trajectory_xy"][-1] == [50, 150]
    tracks.next_frame()
    assert tracks.update(9, "car", [50, 160], [30, 140, 70, 160], 600)["track_id"] == 5


def test_track_filter_ignores_sub_frame_timestamp_jitter_for_velocity():
    tracks = TrackFilter(min_frames=1, smooth_points=1)
    tracks.next_frame()
    tracks.update(1, "car", [0, 100], [0, 80, 20, 100], 0)
    tracks.next_frame()
    # dt=1ms is below MIN_VELOCITY_DT_MS: a big jump must not poison the velocity.
    state = tracks.update(1, "car", [0, 200], [0, 180, 20, 200], 1)
    assert state["track_id"] == 1
    assert tracks._tracks[1]["velocity"] == (0.0, 0.0)


def test_track_filter_stitches_ids_when_two_frames_share_timestamp():
    tracks = TrackFilter(min_frames=1, smooth_points=1)
    tracks.next_frame()
    tracks.update(5, "car", [50, 100], [30, 80, 70, 100], 0)
    tracks.next_frame()  # track 5 lost for this frame
    # A new ByteTrack ID appears at the same timestamp (gap_ms == 0).
    state = tracks.update(9, "car", [50, 100], [30, 80, 70, 100], 0)
    assert state["track_id"] == 5


def test_track_filter_does_not_stitch_far_active_or_old_tracks():
    tracks = TrackFilter(min_frames=1, smooth_points=1)
    tracks.next_frame()
    tracks.update(1, "car", [100, 100], [80, 80, 120, 100], 0)
    tracks.next_frame()
    # Far from the predicted position: a different vehicle.
    assert tracks.update(2, "car", [400, 400], [380, 380, 420, 400], 100)["track_id"] == 2
    # Track 2 is visible in this frame, so a new ID next to it is not merged into it.
    assert tracks.update(3, "car", [405, 400], [385, 380, 425, 400], 100)["track_id"] == 3
    tracks.next_frame()
    # Track 1 has been gone longer than the stitch window.
    late_ms = STITCH_MAX_GAP_MS + 1000
    assert tracks.update(4, "car", [100, 100], [80, 80, 120, 100], late_ms)["track_id"] == 4


def test_red_light_is_caught_when_bytetrack_switches_id_at_stop_line():
    """The car is lost just before the stop line and returns past it with a new ID."""
    from src.traffic_monitor.traffic_rules.engine import RuleEngine
    from src.traffic_monitor.traffic_rules.schemas import SceneConfig, SignalChange, SignalTimeline, TrackFrame

    scene = SceneConfig.from_dict({
        "scene_id": "s", "source_id": "live", "reference_size": [640, 480],
        "roads": {"A": {
            "name": "A", "signal_group": "A", "center_boundary": [],
            "direction_regions": [{"id": "A1", "name": "A1", "allowed_direction": [0, 1],
                                   "polygon": [[0, 0], [300, 0], [300, 480], [0, 480]]}],
            "stop_lines": [{"id": "stop_A1", "direction_region_id": "A1", "line": [[0, 260], [300, 260]]}],
        }},
    })
    timeline = SignalTimeline(timeline_id="t", version=1, video_id="live", mode="live",
                              changes=[SignalChange(at_video_ms=0, phase="B_GREEN")])
    engine = RuleEngine(scene, timeline, rule_run_id="r")
    tracks = TrackFilter(min_frames=3, smooth_points=1)
    events = []
    for frame, (raw_id, y) in enumerate(((7, 200), (7, 220), (7, 240), (None, 0), (12, 290))):
        tracks.next_frame()
        if raw_id is None:
            continue
        state = tracks.update(raw_id, "car", [125, y], [100, y - 40, 150, y], frame * 100)
        if not state["confirmed"]:
            continue
        events += engine.process_frame(TrackFrame.from_dict({
            "camera_id": "c", "frame_index": frame, "segment_id": "seg0",
            "video_timestamp_ms": frame * 100, "processing_size": [640, 480],
            "tracks": [{"track_id": state["track_id"], "vehicle_type": "car", "class_confidence": 0.9,
                        "bbox_xyxy": [100, y - 40, 150, y], "ground_point_xy": state["ground_point_xy"],
                        "observation_kind": "detection"}],
        }))
    assert [(e.rule_type, e.track_id) for e in events] == [("red_light", 7)]


def test_track_filter_old_bytetrack_id_returning_gets_its_own_stable_id():
    tracks = TrackFilter(min_frames=1, smooth_points=1)
    tracks.next_frame()
    tracks.update(5, "car", [100, 100], [80, 80, 120, 100], 0)
    tracks.next_frame()
    assert tracks.update(9, "car", [100, 105], [80, 85, 120, 105], 100)["track_id"] == 5
    # ByteTrack recovers raw ID 5 far away, while stable 5 is still the car seen as raw 9.
    assert tracks.update(5, "car", [500, 400], [480, 380, 520, 400], 100)["track_id"] not in (5, 9)
    tracks.next_frame()
    assert tracks.update(9, "car", [100, 110], [80, 90, 120, 110], 200)["track_id"] == 5


def test_track_filter_60fps_accumulates_velocity_and_stitches():
    tracks = TrackFilter(min_frames=1, smooth_points=1)
    # 60 FPS (~16ms per frame) moving right at 0.5 px/ms (8 px/frame): dt < 25ms every frame!
    for i in range(6):
        tracks.next_frame()
        tracks.update(1, "car", [100 + i * 8, 200], [80 + i * 8, 170, 120 + i * 8, 200], i * 16)
    # Drop 200ms (vehicle moves ~100px to x=240); stitched ID must stay 1 thanks to velocity!
    tracks.next_frame()
    stitched = tracks.update(2, "car", [240, 200], [220, 170, 260, 200], 80 + 200)
    assert stitched["track_id"] == 1


def test_update_frame_does_not_let_new_box_steal_visible_car_id():
    """Box mới (conf cao hơn, đứng trước trong list) không được cướp ID xe đang thấy."""
    tracks = TrackFilter(min_frames=1, smooth_points=1)
    for frame, y in enumerate((100, 110, 120)):
        tracks.next_frame()
        tracks.update_frame(
            [{"raw_id": 5, "vehicle_type": "car", "bbox_xyxy": [30, y - 20, 70, y], "point": [50, y]}],
            frame * 100,
        )
    tracks.next_frame()
    states = tracks.update_frame([
        {"raw_id": 9, "vehicle_type": "car", "bbox_xyxy": [30, 128, 70, 148], "point": [50, 148]},
        {"raw_id": 5, "vehicle_type": "car", "bbox_xyxy": [30, 130, 70, 150], "point": [50, 150]},
    ], 400)
    assert [state["track_id"] for state in states] == [9, 5]
    assert [state["confirmed"] for state in states] == [True, True]


def test_update_frame_stitches_car_braking_at_red_light_after_dropped_frames():
    """Xe chạy nhanh rồi phanh dừng, rớt 2 frame: min(d_pred, d_last) vẫn nối đúng ID."""
    tracks = TrackFilter(min_frames=1, smooth_points=1)
    for frame, y in enumerate((100, 160, 220)):
        tracks.next_frame()
        tracks.update_frame(
            [{"raw_id": 3, "vehicle_type": "car", "bbox_xyxy": [30, y - 30, 70, y], "point": [50, y]}],
            frame * 100,
        )
    for _ in range(2):
        tracks.next_frame()
    states = tracks.update_frame(
        [{"raw_id": 8, "vehicle_type": "car", "bbox_xyxy": [30, 195, 70, 225], "point": [50, 225]}],
        500,
    )
    assert states[0]["track_id"] == 3


def test_update_frame_separates_two_cars_by_colour():
    """Hai xe khác màu đi sát nhau rồi cùng mất: Hungarian + HSV không hoán đổi ID."""
    blue, red = (255, 0, 0), (0, 0, 255)
    tracks = TrackFilter(min_frames=1, smooth_points=1)
    tracks.next_frame()
    states = tracks.update_frame([
        {"raw_id": 1, "vehicle_type": "car", "bbox_xyxy": [80, 20, 130, 70], "point": [105, 70]},
        {"raw_id": 2, "vehicle_type": "car", "bbox_xyxy": [150, 20, 200, 70], "point": [175, 70]},
    ], 0, frame=_frame_with_boxes([((80, 20, 130, 70), blue), ((150, 20, 200, 70), red)]))
    assert [state["track_id"] for state in states] == [1, 2]

    for _ in range(2):
        tracks.next_frame()
    frame = _frame_with_boxes([((100, 25, 150, 75), red), ((160, 25, 210, 75), blue)])
    states = tracks.update_frame([
        {"raw_id": 7, "vehicle_type": "car", "bbox_xyxy": [100, 25, 150, 75], "point": [125, 75]},
        {"raw_id": 8, "vehicle_type": "car", "bbox_xyxy": [160, 25, 210, 75], "point": [185, 75]},
    ], 300, frame=frame)
    # Xe đỏ (raw 7) nhận ID của xe đỏ cũ (2), xe xanh (raw 8) nhận ID xe xanh cũ (1).
    assert [state["track_id"] for state in states] == [2, 1]


def test_update_frame_rejects_bytetrack_teleport_of_old_raw_id():
    """raw_id cũ nhảy sang vị trí xa và khác màu: gỡ alias, không giữ ID của xe cũ."""
    blue, red = (255, 0, 0), (0, 0, 255)
    tracks = TrackFilter(min_frames=1, smooth_points=1)
    for frame in range(2):
        tracks.next_frame()
        tracks.update_frame(
            [{"raw_id": 5, "vehicle_type": "car", "bbox_xyxy": [20, 20, 70, 70], "point": [45, 70]}],
            frame * 100,
            frame=_frame_with_boxes([((20, 20, 70, 70), blue)]),
        )
    tracks.next_frame()
    states = tracks.update_frame(
        [{"raw_id": 5, "vehicle_type": "car", "bbox_xyxy": [260, 140, 310, 190], "point": [285, 190]}],
        200,
        frame=_frame_with_boxes([((260, 140, 310, 190), red)]),
    )
    assert states[0]["track_id"] != 5


def test_update_frame_bridges_dropped_confidence_box_and_leaves_new_ones_untracked():
    """Box mất box.id 1-2 frame vẫn giữ ID; box lạ hoàn toàn không tạo track mới."""
    tracks = TrackFilter(min_frames=3, smooth_points=1)
    for frame, y in enumerate((100, 110, 120)):
        tracks.next_frame()
        tracks.update_frame(
            [{"raw_id": 4, "vehicle_type": "car", "bbox_xyxy": [30, y - 20, 70, y], "point": [50, y]}],
            frame * 100,
        )
    tracks.next_frame()
    states = tracks.update_frame(
        [{"raw_id": None, "vehicle_type": "car", "bbox_xyxy": [30, 128, 70, 148], "point": [50, 148]}],
        400,
    )
    assert states[0]["track_id"] == 4
    assert states[0]["confirmed"] is True
    assert states[0]["bridged"] is True

    tracks.next_frame()
    states = tracks.update_frame(
        [{"raw_id": None, "vehicle_type": "car", "bbox_xyxy": [400, 300, 440, 340], "point": [420, 340]}],
        500,
    )
    assert states[0]["track_id"] is None
    assert 4 in tracks._tracks  # track cũ vẫn còn, chỉ box lạ là không được tạo mới


def test_track_filter_fast_ema_sticky_class_and_coasting():
    """EMA nhanh không bị trễ; nhãn xe được chốt chống nháy; coasting giữ nhãn khi rớt frame."""
    tracks = TrackFilter(min_frames=2, smooth_points=1, smooth_alpha=0.8,
                         coast_moving_ms=800, coast_static_ms=1500)
    # Xe chạy xuống 3 frame; frame 3 nháy thành truck nhưng phải giữ nhãn car.
    for frame_idx, (y, cls) in enumerate(((200, "car"), (240, "car"), (280, "truck"))):
        tracks.next_frame()
        states = tracks.update_frame(
            [{"raw_id": 11, "vehicle_type": cls, "bbox_xyxy": [80, y - 40, 140, y], "point": [110, y]}],
            frame_idx * 100,
        )
    assert states[0]["confirmed"] is True
    assert states[0]["vehicle_type"] == "car"  # sticky label chống chớp car <-> truck
    # EMA alpha=0.8 phản ứng ngay ở ~272 thay vì trễ ở 240 như trung bình cộng 3 frame.
    assert states[0]["ground_point_xy"][1] >= 270

    # Frame tiếp theo YOLO bỏ sót xe -> coasted_tracks giữ nhãn với observation_kind="prediction".
    tracks.next_frame()
    coasted = tracks.coasted_tracks(300, frame_size=[640, 480])
    assert len(coasted) == 1
    assert coasted[0]["track_id"] == 11
    assert coasted[0]["vehicle_type"] == "car"
    assert coasted[0]["observation_kind"] == "prediction"
    assert coasted[0]["bbox_xyxy"][3] > 280  # dự đoán tiến thêm nhẹ theo vận tốc

    # Quá thời gian giữ tối đa (800ms cho xe đang chạy) -> tự tắt để không thành bóng ma.
    tracks.next_frame()
    assert tracks.coasted_tracks(250 + 1000, frame_size=[640, 480]) == []


def test_box_in_roi_accepts_center_or_bottom_and_rejects_outside():
    square = [[100, 100], [300, 100], [300, 300], [100, 300]]
    # Đáy xe y=305 vừa lệch mép dưới 5px, nhưng tâm thân y=275 đã nằm trong đường -> vẫn nhận.
    assert box_in_roi([180, 245, 220, 305], [square]) is True
    # Nằm hoàn toàn ngoài vỉa hè -> từ chối.
    assert box_in_roi([10, 10, 50, 50], [square]) is False


def test_direct_tracking_assigns_id_on_frame_1_and_tracks_zero_iou_fast_car():
    """Chế độ direct_tracking: cấp ID ngay Frame 1 và giữ ID qua bước nhảy IoU = 0."""
    tracks = TrackFilter(min_frames=2, smooth_points=1, smooth_alpha=0.8)
    tracks.next_frame()
    s1 = tracks.update_frame(
        [{"raw_id": None, "class_confidence": 0.25, "vehicle_type": "car",
          "bbox_xyxy": [100, 100, 140, 140], "point": [120, 140]}],
        now_ms=0, direct_tracking=True,
    )
    assert s1[0]["track_id"] == 1
    assert s1[0]["confirmed"] is False

    # Frame 2: xe chạy nhanh 65px xuống (IoU với frame 1 = 0.0!) -> vẫn giữ ID = 1 và confirmed = True.
    tracks.next_frame()
    s2 = tracks.update_frame(
        [{"raw_id": None, "class_confidence": 0.25, "vehicle_type": "car",
          "bbox_xyxy": [100, 165, 140, 205], "point": [120, 205]}],
        now_ms=200, direct_tracking=True,
    )
    assert s2[0]["track_id"] == 1
    assert s2[0]["confirmed"] is True
    assert s2[0]["velocity_px_per_ms"][1] > 0.1

    # Detection conf=0.14 (< 0.20) gần track 1 nối tiếp được; ở xa không tự tạo ID mới.
    tracks.next_frame()
    s3 = tracks.update_frame([
        {"raw_id": None, "class_confidence": 0.14, "vehicle_type": "car",
         "bbox_xyxy": [100, 225, 140, 265], "point": [120, 265]},
        {"raw_id": None, "class_confidence": 0.14, "vehicle_type": "car",
         "bbox_xyxy": [450, 400, 490, 440], "point": [470, 440]},
    ], now_ms=400, direct_tracking=True)
    assert s3[0]["track_id"] == 1 and s3[0]["bridged"] is True
    assert s3[1]["track_id"] is None


def test_tabletop_proxy_filter_and_quarter_edge_roi():
    assert is_usable_tabletop_proxy_box([100, 100, 160, 145], 640, 480, 0.35) is True
    # Quá lớn (bằng 25% khung hình -> bàn/bảng mạch) hoặc conf < 0.14 hoặc quá dẹt -> từ chối
    assert is_usable_tabletop_proxy_box([0, 0, 320, 240], 640, 480, 0.80) is False
    assert is_usable_tabletop_proxy_box([100, 100, 160, 145], 640, 480, 0.12) is False
    assert is_usable_tabletop_proxy_box([100, 100, 300, 120], 640, 480, 0.50) is False

    # Điểm 1/4 bên phải box nằm trong ROI (tâm và đáy vừa chớm ngoài mép trái) -> vẫn nhận
    square = [[125, 100], [300, 100], [300, 300], [125, 300]]
    assert box_in_roi([100, 270, 140, 315], [square]) is True
    assert box_in_roi([10, 10, 50, 50], [square]) is False


def test_visual_template_follower_tracks_motion_blur_and_keeps_id():
    """Khi YOLO rớt vì xe chạy nhanh + nhòe chuyển động, Visual Template Follower bám đúng xe và giữ ID."""
    bg = np.full((320, 640, 3), 210, dtype=np.uint8)
    patch = np.zeros((44, 68, 3), dtype=np.uint8)
    patch[:] = (200, 40, 20)
    patch[8:36, 12:56] = (40, 200, 230)
    patch[16:28, 44:62] = (30, 30, 230)

    def draw_at(x1, y1, blur_k=1):
        img = bg.copy()
        img[y1:y1 + 44, x1:x1 + 68] = patch
        if blur_k > 1:
            k = np.zeros((blur_k, blur_k), dtype=np.float32)
            k[blur_k // 2, :] = 1.0 / blur_k
            img = cv2.filter2D(img, -1, k)
        return img

    tracks = TrackFilter(min_frames=2, smooth_points=1, smooth_alpha=0.8, new_track_conf=LIVE_NEW_TRACK_CONF)
    for fidx, x1 in enumerate((80, 110)):
        tracks.next_frame()
        states = tracks.update_frame(
            [{"raw_id": None, "class_confidence": 0.15, "vehicle_type": "car",
              "bbox_xyxy": [x1, 140, x1 + 68, 184], "point": [x1 + 34, 184]}],
            now_ms=fidx * 100, frame=draw_at(x1, 140), direct_tracking=True,
        )
    assert states[0]["track_id"] == 1 and states[0]["confirmed"] is True

    # Frame tiếp theo: xe phóng vọt +140px (tới x1=250) kèm nhòe 21px làm YOLO rớt detection!
    tracks.next_frame()
    blurred_frame = draw_at(250, 140, blur_k=21)
    coasted = tracks.coasted_tracks(250, frame_size=[640, 320], frame=blurred_frame, active_boxes=[])
    assert len(coasted) == 1
    assert coasted[0]["track_id"] == 1
    assert coasted[0]["visual_tracked"] is True
    assert coasted[0]["observation_kind"] == "prediction"
    assert abs(coasted[0]["bbox_xyxy"][0] - 250) <= 12
    assert coasted[0]["velocity_px_per_ms"][0] > 0.2

    # Khi xe rẽ góc 90 độ xuống dưới và YOLO thấy lại ở [255, 220] -> vẫn nối đúng ID=1 nhờ visual_point!
    tracks.next_frame()
    re_states = tracks.update_frame(
        [{"raw_id": None, "class_confidence": 0.45, "vehicle_type": "car",
          "bbox_xyxy": [255, 210, 323, 254], "point": [289, 254]}],
        now_ms=400, frame=draw_at(255, 210), direct_tracking=True,
    )
    assert re_states[0]["track_id"] == 1

    # Nếu xe rời khỏi ảnh hoàn toàn -> template score thấp, không bám bóng ma lên nền trống.
    tracks.next_frame()
    ghosts = tracks.coasted_tracks(550, frame_size=[640, 320], frame=bg, active_boxes=[])
    assert all(not g["visual_tracked"] for g in ghosts)


def test_expanded_gate_stitches_fast_accelerating_car_from_rest():
    """Xe đột ngột phóng nhanh từ đứng yên sau khi mất dấu 400ms vẫn giữ đúng ID (nhưng không ghép nhầm xe khác màu)."""
    blue, red = (255, 0, 0), (0, 0, 255)
    frame0 = _frame_with_boxes([((80, 100, 130, 140), blue)], size=(200, 640))
    tracks = TrackFilter(min_frames=1, smooth_points=1, new_track_conf=LIVE_NEW_TRACK_CONF)
    for fidx in range(2):
        tracks.next_frame()
        tracks.update_frame(
            [{"raw_id": None, "class_confidence": 0.6, "vehicle_type": "car",
              "bbox_xyxy": [80, 100, 130, 140], "point": [105, 140]}],
            now_ms=fidx * 100, frame=frame0, direct_tracking=True,
        )
    # Rớt 400ms (không có frame cho visual track), xe cùng màu xanh phóng xa 220px tới x=300
    tracks.next_frame()
    frame_fast = _frame_with_boxes([((300, 100, 350, 140), blue)], size=(200, 640))
    st = tracks.update_frame(
        [{"raw_id": None, "class_confidence": 0.6, "vehicle_type": "car",
          "bbox_xyxy": [300, 100, 350, 140], "point": [325, 140]}],
        now_ms=500, frame=frame_fast, direct_tracking=True,
    )
    assert st[0]["track_id"] == 1

    # Nếu ở xa 220px đó lại là xe màu ĐỎ -> bị appearance guard từ chối và cấp ID mới
    tracks.next_frame()
    frame_red = _frame_with_boxes([((520, 100, 570, 140), red)], size=(200, 640))
    st_diff = tracks.update_frame(
        [{"raw_id": None, "class_confidence": 0.6, "vehicle_type": "car",
          "bbox_xyxy": [520, 100, 570, 140], "point": [545, 140]}],
        now_ms=900, frame=frame_red, direct_tracking=True,
    )
    assert st_diff[0]["track_id"] != 1


def _make_textured_car(w: int, h: int, body_bgr, accent_bgr=(40, 200, 230)):
    patch = np.full((h, w, 3), body_bgr, dtype=np.uint8)
    patch[max(2, h // 5):max(4, 4 * h // 5), max(2, w // 5):max(4, 4 * w // 5)] = accent_bgr
    patch[max(1, h // 3):max(3, 2 * h // 3), max(2, 2 * w // 3):max(4, w - 3)] = (25, 25, 220)
    return patch


def test_visual_static_lock_keeps_parked_car_id_indefinitely_and_drops_when_removed():
    """Xe đứng yên mất YOLO liên tục 10 giây vẫn giữ đúng 1 ID; nhấc xe ra thì tự tắt sau 2s."""
    bg = np.full((360, 640, 3), 205, dtype=np.uint8)
    car_patch = _make_textured_car(70, 48, (35, 35, 35))
    frame_car = bg.copy()
    frame_car[150:198, 120:190] = car_patch

    tracks = TrackFilter(min_frames=2, smooth_points=1, smooth_alpha=0.78, new_track_conf=LIVE_NEW_TRACK_CONF)
    for fidx in range(3):
        tracks.next_frame()
        st = tracks.update_frame(
            [{"raw_id": None, "class_confidence": 0.5, "vehicle_type": "car",
              "bbox_xyxy": [120, 150, 190, 198], "point": [155, 198]}],
            now_ms=fidx * 100, frame=frame_car, direct_tracking=True,
        )
    assert st[0]["track_id"] == 1 and st[0]["confirmed"] is True

    # Mất YOLO liên tục 10.000 ms (vượt xa 2s & 4s cũ): vẫn giữ ID=1 nhờ Visual Static Lock!
    for step in range(1, 51):
        tracks.next_frame()
        now_ms = 200 + step * 200
        coasted = tracks.coasted_tracks(now_ms, frame_size=[640, 360], frame=frame_car, active_boxes=[])
        assert len(coasted) == 1
        assert coasted[0]["track_id"] == 1
        assert coasted[0]["static_locked"] is True
        assert coasted[0]["observation_kind"] == "prediction"

    # Giây thứ 11 YOLO thấy lại xe -> vẫn nối về đúng ID=1!
    tracks.next_frame()
    resumed = tracks.update_frame(
        [{"raw_id": None, "class_confidence": 0.5, "vehicle_type": "car",
          "bbox_xyxy": [120, 150, 190, 198], "point": [155, 198]}],
        now_ms=10_400, frame=frame_car, direct_tracking=True,
    )
    assert resumed[0]["track_id"] == 1

    # Nhấc xe ra khỏi sa bàn (chỉ còn nền trắng trống): sau > coast_static_ms (2s) nhãn biến mất sạch.
    tracks.next_frame()
    assert tracks.coasted_tracks(12_600, frame_size=[640, 360], frame=bg, active_boxes=[]) == []


def test_fast_car_passing_parked_car_never_steals_id():
    """Xe đen chạy nhanh lướt sát xe bạc đứng yên và bị rớt 1 frame -> không bao giờ cướp/nhảy ID."""
    bg = np.full((400, 640, 3), 205, dtype=np.uint8)
    black_car = _make_textured_car(64, 46, (25, 25, 25), accent_bgr=(90, 90, 90))
    silver_car = _make_textured_car(68, 46, (215, 210, 205), accent_bgr=(140, 150, 165))

    def render(black_x):
        img = bg.copy()
        img[140:186, 280:348] = silver_car
        img[200:246, black_x:black_x + 64] = black_car
        return img

    tracks = TrackFilter(min_frames=2, smooth_points=1, smooth_alpha=0.78, new_track_conf=LIVE_NEW_TRACK_CONF)
    # Seed xe đen (ID:1) chạy sang phải (120 -> 190 -> 250) và xe bạc đứng yên (ID:2) ở x=280.
    for fidx, bx in enumerate((120, 190, 250)):
        tracks.next_frame()
        st = tracks.update_frame([
            {"raw_id": None, "class_confidence": 0.6, "vehicle_type": "car",
             "bbox_xyxy": [bx, 200, bx + 64, 246], "point": [bx + 32, 246]},
            {"raw_id": None, "class_confidence": 0.6, "vehicle_type": "car",
             "bbox_xyxy": [280, 140, 348, 186], "point": [314, 186]},
        ], now_ms=fidx * 100, frame=render(bx), direct_tracking=True)
    assert [s["track_id"] for s in st] == [1, 2]

    # Frame rớt mất cả 2 hoặc chỉ thấy xe bạc: xe bạc giữ khóa ID:2, xe đen coast qua x=310 (gần xe bạc!).
    tracks.next_frame()
    coasted = tracks.coasted_tracks(300, frame_size=[640, 400], frame=render(315), active_boxes=[])
    by_id = {c["track_id"]: c for c in coasted}
    assert 2 in by_id and by_id[2]["bbox_xyxy"][0] >= 270 and by_id[2]["bbox_xyxy"][1] <= 150

    # Frame kế tiếp: xe đen thoát sang x=380 (chỉ còn thấy mỗi box xe đen, xe bạc tạm rớt YOLO!)
    # ID:2 đang ngồi nguyên tại [280, 140] -> ID:2 KHÔNG ĐƯỢC phép nhảy sang [380, 200]; xe đen giữ đúng ID:1!
    tracks.next_frame()
    st_after = tracks.update_frame([
        {"raw_id": None, "class_confidence": 0.6, "vehicle_type": "car",
         "bbox_xyxy": [380, 200, 444, 246], "point": [412, 246]},
    ], now_ms=420, frame=render(380), direct_tracking=True)
    assert st_after[0]["track_id"] == 1
    coasted_after = tracks.coasted_tracks(420, frame_size=[640, 400], frame=render(380), active_boxes=[[380, 200, 444, 246]])
    assert [c["track_id"] for c in coasted_after] == [2]


def test_lab_appearance_and_still_here_block_black_to_white_silver_jump():
    """Xe đen ở Đường A không bao giờ nối nhầm sang xe trắng-bạc ở Đường B (cùng ít bão hòa HSV)."""
    bg = np.full((360, 800, 3), 205, dtype=np.uint8)
    black_car = _make_textured_car(72, 64, (22, 22, 24), accent_bgr=(70, 70, 75))
    white_silver = _make_textured_car(84, 54, (225, 228, 232), accent_bgr=(165, 175, 190))
    frame = bg.copy()
    frame[81:145, 468:540] = black_car
    frame[204:258, 649:733] = white_silver

    tracks = TrackFilter(min_frames=1, smooth_points=1, new_track_conf=LIVE_NEW_TRACK_CONF)
    for fidx in range(2):
        tracks.next_frame()
        st = tracks.update_frame([
            {"raw_id": None, "class_confidence": 0.6, "vehicle_type": "car",
             "bbox_xyxy": [468, 81, 540, 145], "point": [504, 145]},
        ], now_ms=fidx * 100, frame=frame, direct_tracking=True)
    assert st[0]["track_id"] == 1

    # Gap 1000ms: xe đen không xuất hiện trong YOLO, chỉ có box trắng-bạc cách ~216px -> phải cấp ID mới!
    tracks.next_frame()
    st_other = tracks.update_frame([
        {"raw_id": None, "class_confidence": 0.6, "vehicle_type": "car",
         "bbox_xyxy": [649, 204, 733, 258], "point": [691, 258]},
    ], now_ms=1100, frame=frame, direct_tracking=True)
    assert st_other[0]["track_id"] != 1


def test_tabletop_road_detector_finds_low_contrast_car_and_skips_dark_or_yolo_covered():
    """TabletopRoadDetector bắt được xe trắng-bạc trên nền đường sáng, bỏ qua khung tối và vùng đã có YOLO."""
    detector = TabletopRoadDetector()
    rois = [[[250, 40], [450, 40], [450, 440], [250, 440]], [[60, 180], [740, 180], [740, 300], [60, 300]]]

    # 1) Khung hình tối (mock://droidcam) -> trả về rỗng
    dark_frame = np.full((480, 800, 3), 18, dtype=np.uint8)
    assert detector.detect(dark_frame, rois) == []

    # 2) Nền đường trắng sa bàn với xe bạc (kém tương phản) ở [610, 205, 695, 255] và xe đen YOLO đã bắt ở [300, 90, 365, 160]
    road_frame = np.full((480, 800, 3), 215, dtype=np.uint8)
    # Vùng cỏ xanh bên ngoài ROI
    road_frame[0:175, 0:245] = (40, 140, 40)
    # Xe bạc trên đường B
    road_frame[205:255, 610:695] = _make_textured_car(85, 50, (175, 178, 182), accent_bgr=(130, 138, 145))
    # Xe đen trên đường A đã được YOLO bắt
    road_frame[90:160, 300:365] = _make_textured_car(65, 70, (25, 25, 30), accent_bgr=(80, 80, 90))

    found = detector.detect(road_frame, rois, exclude_boxes=[[300, 90, 365, 160]])
    assert len(found) == 1
    fx1, fy1, fx2, fy2 = found[0]
    assert 595 <= fx1 <= 625 and 680 <= fx2 <= 710
    assert 195 <= fy1 <= 215 and 245 <= fy2 <= 265


def test_tabletop_road_detector_ignores_led_glare_halo():
    """Quầng sáng đèn LED xanh/đỏ chiếu lên mặt đường trắng không bị tách thành ứng viên xe."""
    detector = TabletopRoadDetector()
    rois = [[[80, 60], [720, 60], [720, 420], [80, 420]]]
    road = np.full((480, 800, 3), 215, dtype=np.uint8)
    # Vẽ quầng LED xanh lá chói ở tâm + mờ dần ra ngoài (sáng hơn mặt đường nền)
    glow = np.zeros_like(road, dtype=np.float32)
    cv2.circle(glow, (400, 240), 12, (30, 255, 30), -1)
    glow = cv2.GaussianBlur(glow, (41, 41), 0)
    road = np.clip(road.astype(np.float32) + glow * 0.9, 0, 255).astype(np.uint8)
    cv2.circle(road, (400, 240), 6, (190, 255, 190), -1)
    assert detector.detect(road, rois) == []


def test_surface_vehicle_verifier_accepts_only_real_vehicles_and_caches():
    """SurfaceVehicleVerifier chỉ nhận lớp xe thật ở tâm crop, loại vật lạ/person áp đảo, và cache đúng."""
    class FakeVal:
        def __init__(self, v):
            self.v = v

        def item(self):
            return self.v

        def tolist(self):
            return self.v

    class FakeVerifierModel:
        def __init__(self, mode="car"):
            self.mode = mode
            self.calls = 0

        def predict(self, views, *args, **kwargs):
            self.calls += 1
            batch = views if isinstance(views, list) else [views]
            out = []
            for view in batch:
                h, w = view.shape[:2]
                if self.mode == "car":
                    boxes = [SimpleNamespace(xyxy=[FakeVal([w * 0.25, h * 0.25, w * 0.75, h * 0.75])], cls=FakeVal(2), conf=FakeVal(0.42))]
                elif self.mode == "person_dominant":
                    boxes = [
                        SimpleNamespace(xyxy=[FakeVal([w * 0.25, h * 0.25, w * 0.75, h * 0.75])], cls=FakeVal(0), conf=FakeVal(0.75)),
                        SimpleNamespace(xyxy=[FakeVal([w * 0.25, h * 0.25, w * 0.75, h * 0.75])], cls=FakeVal(3), conf=FakeVal(0.18)),
                    ]
                elif self.mode == "off_center":
                    boxes = [SimpleNamespace(xyxy=[FakeVal([0, 0, w * 0.25, h * 0.25])], cls=FakeVal(2), conf=FakeVal(0.90))]
                else:
                    boxes = []
                out.append(SimpleNamespace(boxes=boxes, names={0: "person", 2: "car", 3: "motorcycle"}))
            return out

    frame_dark = _frame_with_boxes([((120, 100, 190, 150), (30, 30, 35))], size=(300, 400))
    frame_red = _frame_with_boxes([((120, 100, 190, 150), (20, 20, 230))], size=(300, 400))

    # 1) Không có lớp xe -> từ chối và cache lần 2 (không gọi lại model)
    v = SurfaceVehicleVerifier()
    m_empty = FakeVerifierModel("empty")
    assert v.verify(m_empty, "cpu", "pytorch", frame_dark, [[120, 100, 190, 150]], now_ms=100) == []
    assert m_empty.calls == 1
    assert v.verify(m_empty, "cpu", "pytorch", frame_dark, [[120, 100, 190, 150]], now_ms=300) == []
    assert m_empty.calls == 1  # trúng cache từ chối

    # Đổi sang xe màu đỏ ở cùng chỗ -> cache miss vì ngoại hình đổi -> xác minh thành 'car'
    m_car = FakeVerifierModel("car")
    verified = v.verify(m_car, "cpu", "pytorch", frame_red, [[120, 100, 190, 150]], now_ms=500)
    assert len(verified) == 1
    assert verified[0]["vehicle_type"] == "car"
    assert verified[0]["class_confidence"] == 0.42
    assert m_car.calls == 1

    # 2) Lớp person áp đảo (0.75 >= 2*0.18) -> từ chối
    v2 = SurfaceVehicleVerifier()
    assert v2.verify(FakeVerifierModel("person_dominant"), "cpu", "pytorch", frame_dark, [[120, 100, 190, 150]], now_ms=100) == []

    # 3) Xe nằm lệch góc padding (không nằm ở tâm ứng viên) -> từ chối
    v3 = SurfaceVehicleVerifier()
    assert v3.verify(FakeVerifierModel("off_center"), "cpu", "pytorch", frame_dark, [[120, 100, 190, 150]], now_ms=100) == []


def test_swapping_different_colored_car_at_exact_same_slot_gets_new_id():
    """Nhấc xe đỏ ra và đặt xe xanh vào ĐÚNG vị trí cũ (IoU=1.0) trong vòng 4s -> phải cấp ID mới;
    đặt lại ĐÚNG xe đỏ cũ trong vòng 4s -> nhận lại ID cũ."""
    red, blue = (20, 20, 235), (235, 30, 20)
    frame_red = _frame_with_boxes([((100, 60, 160, 110), red)], size=(200, 320))
    frame_blue = _frame_with_boxes([((100, 60, 160, 110), blue)], size=(200, 320))

    tracks = TrackFilter(min_frames=2, smooth_points=1, new_track_conf=LIVE_NEW_TRACK_CONF)
    for fidx in range(3):
        tracks.next_frame()
        st = tracks.update_frame(
            [{"raw_id": None, "class_confidence": 0.6, "vehicle_type": "car",
              "bbox_xyxy": [100, 60, 160, 110], "point": [130, 110]}],
            now_ms=fidx * 100, frame=frame_red, direct_tracking=True,
        )
    assert st[0]["track_id"] == 1

    # Tráo sang xe XANH ở đúng cùng bbox sau 150ms (active_lock) -> KHÔNG được ăn ID:1
    tracks.next_frame()
    st_blue_fast = tracks.update_frame(
        [{"raw_id": None, "class_confidence": 0.6, "vehicle_type": "car",
          "bbox_xyxy": [100, 60, 160, 110], "point": [130, 110]}],
        now_ms=350, frame=frame_blue, direct_tracking=True,
    )
    assert st_blue_fast[0]["track_id"] != 1

    # Nhấc xe xanh đi, đặt lại ĐÚNG xe ĐỎ cũ vào vị trí cũ sau 1200ms -> nhận lại ID:1
    tracks.next_frame()
    st_red_back = tracks.update_frame(
        [{"raw_id": None, "class_confidence": 0.6, "vehicle_type": "car",
          "bbox_xyxy": [100, 60, 160, 110], "point": [130, 110]}],
        now_ms=1400, frame=frame_red, direct_tracking=True,
    )
    assert st_red_back[0]["track_id"] == 1


def test_hidden_tentative_flicker_reclaims_id_and_unconfirmed_expires_fast():
    """Nhiễu 1 frame ẩn (surface) tự thu hồi ID để không nhảy số; track chưa xác nhận không nối quá 1s."""
    tracks = TrackFilter(min_frames=2, smooth_points=1, new_track_conf=LIVE_NEW_TRACK_CONF)
    # Frame 1: box surface ẩn nhấp nháy 1 frame (nhận tạm ID=1)
    tracks.next_frame()
    s1 = tracks.update_frame(
        [{"raw_id": None, "class_confidence": 0.4, "vehicle_type": "car",
          "bbox_xyxy": [50, 50, 100, 90], "point": [75, 90], "hidden_tentative": True}],
        now_ms=0, direct_tracking=True,
    )
    assert s1[0]["track_id"] == 1 and s1[0]["confirmed"] is False

    # 3 frame trống tiếp theo -> track ẩn tự hủy và trả lại bộ đếm ID về 1
    for _ in range(3):
        tracks.next_frame()
    assert 1 not in tracks._tracks

    # Xe thật xuất hiện ở chỗ khác -> vẫn nhận ID=1 (không bị nhảy cóc lên ID=2)
    s_real = tracks.update_frame(
        [{"raw_id": None, "class_confidence": 0.7, "vehicle_type": "car",
          "bbox_xyxy": [200, 120, 260, 170], "point": [230, 170]}],
        now_ms=300, direct_tracking=True,
    )
    assert s_real[0]["track_id"] == 1

    # Track chưa xác nhận (tuổi 1) mất > 1200ms -> không được nối sang xe mới ở cùng vị trí
    tracks.next_frame()
    s_after_gap = tracks.update_frame(
        [{"raw_id": None, "class_confidence": 0.7, "vehicle_type": "car",
          "bbox_xyxy": [200, 120, 260, 170], "point": [230, 170]}],
        now_ms=1600, direct_tracking=True,
    )
    assert s_after_gap[0]["track_id"] == 2
