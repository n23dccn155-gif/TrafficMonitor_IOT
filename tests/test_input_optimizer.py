import numpy as np

from monitor.services.input_optimizer import (
    FORGET_AFTER_FRAMES, STITCH_MAX_GAP_MS, TrackFilter, adaptive_imgsz, box_in_roi,
    box_to_frame, point_in_roi, roi_rect, scene_polygons, yolo_input_size,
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
