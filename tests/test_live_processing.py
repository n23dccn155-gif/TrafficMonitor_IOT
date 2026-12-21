import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import numpy as np
from django.test import override_settings

from monitor.models import RuleRunRecord, SceneConfigRecord, ViolationEventRecord
from monitor.services.arduino_signal_service import ArduinoSignalService
from monitor.services.droidcam_service import DroidCamManager
from monitor.services.live_signal_timer import LiveSignalTimer
from monitor.services.live_processing_service import (
    INFERENCE_MAX_CONSECUTIVE_FAILURES, LiveProcessingManager, is_usable_vehicle_box,
)
from src.traffic_monitor.traffic_rules.engine import RuleEngine
from src.traffic_monitor.traffic_rules.schemas import SignalTimeline


def test_camera_reuses_live_reader_and_rejects_stale_frame():
    camera = DroidCamManager.get_instance()
    try:
        camera.connect("mock://droidcam")
        previous_stop = camera._stop_event
        previous_thread = camera._thread
        camera.connect("mock://droidcam")
        assert camera._stop_event is previous_stop
        assert camera._thread is previous_thread
        camera._stop_event.set()
        camera._thread.join(timeout=1)
        with camera._lock:
            camera.latest_timestamp_ms = int(time.time() * 1000) - 3000
        assert camera.get_latest_jpeg(max_age_ms=2000) is None
        assert camera.get_status()["connected"] is False
    finally:
        camera.stop()


def test_snapshot_fallback_keeps_advancing_frames():
    class ClosedCapture:
        def set(self, *args):
            pass

        def isOpened(self):
            return False

        def release(self):
            pass

    camera = DroidCamManager()
    frames_fetched = [0]

    def fetch_snapshot(_candidate):
        frames_fetched[0] += 1
        return np.full((24, 32, 3), frames_fetched[0] % 255, dtype=np.uint8)

    try:
        with patch("monitor.services.droidcam_service.cv2.VideoCapture", return_value=ClosedCapture()), \
                patch.object(camera, "_snapshot_candidates", return_value=["http://camera/frame.jpg"]), \
                patch.object(camera, "_fetch_snapshot_candidate", side_effect=fetch_snapshot):
            camera.connect("http://camera/video")
            with camera._lock:
                first = int(camera.latest_frame[0, 0, 0])
            deadline = time.monotonic() + 1
            while time.monotonic() < deadline and frames_fetched[0] < 3:
                time.sleep(0.02)
            with camera._lock:
                later = int(camera.latest_frame[0, 0, 0])
            assert frames_fetched[0] >= 3
            assert later != first
            assert camera.get_status()["connected"] is True
    finally:
        camera.stop()


def test_full_frame_car_detection_is_not_used_for_violations():
    assert is_usable_vehicle_box([1, 1, 639, 479], 640, 480) is False
    assert is_usable_vehicle_box([646, 0, 1275, 610], 1280, 709) is False
    assert is_usable_vehicle_box([100, 100, 180, 150], 640, 480) is True


def test_live_manual_phase_uses_change_time_not_last_processed_frame():
    manager = LiveProcessingManager()
    manager.status = "RUNNING"
    manager._start_monotonic_ms = int(time.monotonic() * 1000) - 5000
    manager.latest_tracks = {"video_timestamp_ms": 100}
    manager.timeline = SignalTimeline(timeline_id="live_test", version=1, video_id="live", mode="live", changes=[])
    manager.signal_timer = LiveSignalTimer(manager.timeline, {"mode": "manual", "phase": "A_GREEN"})
    assert manager.set_signal({"mode": "manual", "phase": "B_GREEN"}) is True
    assert manager.timeline.changes[-1].phase == "B_GREEN"
    assert manager.timeline.changes[-1].at_video_ms >= 4900
    manager.set_signal({"mode": "manual", "phase": "ALL_YELLOW"})
    assert manager.timeline.changes[-1].phase == "ALL_YELLOW"
    with pytest.raises(ValueError):
        manager.set_signal({"mode": "manual", "phase": "UNKNOWN"})


@pytest.mark.django_db
def test_live_start_is_accepted_without_waiting_for_model(client):
    camera = DroidCamManager.get_instance()
    camera.connect("mock://droidcam")
    scene = SceneConfigRecord.objects.create(
        scene_id="scene_live", source_id="live", version=1,
        data_json={"scene_id": "scene_live", "source_id": "live", "reference_size": [640, 480], "roads": {}},
    )
    manager = LiveProcessingManager.get_instance()
    try:
        with patch.object(LiveProcessingManager, "_worker") as worker, patch.object(LiveProcessingManager, "prepare"):
            response = client.post(
                "/api/live/processing/",
                data=json.dumps({"scene_config_id": scene.scene_id, "signal": {"mode": "manual", "phase": "A_GREEN"}}),
                content_type="application/json",
            )
            assert response.status_code == 202
            assert response.json()["status"] == "STARTING"
            assert response.json()["run_id"].startswith("live_")
            worker.assert_called_once()
            status = client.get("/api/live/processing/").json()
            assert status["phase"] == "A_GREEN"
            phase = client.post(
                "/api/live/phase/", data=json.dumps({"mode": "manual", "phase": "B_GREEN"}),
                content_type="application/json",
            )
            assert phase.status_code == 200
            assert manager.timeline.changes[-1].phase == "B_GREEN"
    finally:
        manager.stop()
        camera.stop()


@pytest.mark.django_db
def test_events_can_be_filtered_by_live_run(client):
    first = RuleRunRecord.objects.create(rule_run_id="live_first")
    second = RuleRunRecord.objects.create(rule_run_id="live_second")
    for run, event_id in ((first, "first"), (second, "second")):
        ViolationEventRecord.objects.create(
            event_id=event_id, rule_run=run, rule_type="wrong_way",
            track_id=1, event_timestamp_ms=100, bbox_xyxy=[0, 0, 1, 1],
        )
    response = client.get("/api/events/?run_id=live_first")
    assert response.status_code == 200
    assert [event["event_id"] for event in response.json()["events"]] == ["first"]


@pytest.mark.django_db(transaction=True)
def test_live_worker_processes_shared_camera_frames(client):
    camera = DroidCamManager.get_instance()
    camera.connect("mock://droidcam")
    scene = SceneConfigRecord.objects.create(
        scene_id="scene_live_worker", source_id="live", version=1,
        data_json={"scene_id": "scene_live_worker", "source_id": "live", "reference_size": [640, 480], "roads": {}},
    )
    manager = LiveProcessingManager.get_instance()
    manager.stop()
    previous_model = manager._model
    previous_error = manager._model_error
    previous_ready = manager._model_ready.is_set()
    class OversizedBoxes(list):
        id = np.array([1])

    oversized = SimpleNamespace(
        id=np.array([1]), xyxy=np.array([[0, 0, 640, 480]]),
        cls=np.array([2]), conf=np.array([0.9]),
    )
    fake_model = SimpleNamespace(
        predict=lambda *args, **kwargs: [],
        track=lambda *args, **kwargs: [SimpleNamespace(
            boxes=OversizedBoxes([oversized]), names={2: "car"},
        )],
        predictor=None,
    )
    try:
        manager._model = (fake_model, "cpu")
        manager._model_error = ""
        manager._model_ready.set()
        with patch.object(manager, "prepare"):
            response = client.post(
                "/api/live/processing/",
                data=json.dumps({"scene_config_id": scene.scene_id, "signal": {"mode": "manual", "phase": "A_GREEN"}}),
                content_type="application/json",
            )
            assert response.status_code == 202
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                status = client.get("/api/live/processing/").json()
                if status["status"] == "RUNNING":
                    break
                time.sleep(0.05)
            assert status["status"] == "RUNNING", status
            assert status["frame"]["processing_size"] == [640, 480]
            assert status["frame"]["tracks"] == []
            assert status["frame"]["detection_stats"]["rejected_boxes"] == 1
            assert RuleRunRecord.objects.filter(rule_run_id=status["run_id"]).exists()
    finally:
        manager.stop()
        camera.stop()
        manager._model = previous_model
        manager._model_error = previous_error
        if not previous_ready:
            manager._model_ready.clear()


@pytest.mark.django_db(transaction=True)
def test_live_reports_yolo_unavailable_without_motion_fallback():
    camera = DroidCamManager.get_instance()
    camera.connect("mock://droidcam")
    scene = SceneConfigRecord.objects.create(
        scene_id="scene_motion_without_yolo", source_id="live", version=1,
        data_json={"scene_id": "scene_motion_without_yolo", "source_id": "live",
                   "reference_size": [640, 480], "roads": {}},
    )
    manager = LiveProcessingManager.get_instance()
    manager.stop()
    previous_model = manager._model
    previous_error = manager._model_error
    previous_ready = manager._model_ready.is_set()
    try:
        manager._model = None
        manager._model_error = "YOLO unavailable in test"
        manager._model_ready.set()
        with patch.object(manager, "prepare"):
            run_id = manager.start(scene, {"mode": "manual", "phase": "A_GREEN"})["run_id"]
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                status = manager.get_status()
                if status["status"] == "RUNNING" and status["frame"]:
                    break
                time.sleep(0.05)
            assert status["status"] == "RUNNING", status
            assert status["run_id"] == run_id
            assert status["frame"]["detection_stats"]["raw_boxes"] == 0
            assert status["detector_warning"] == "YOLO unavailable in test"
            assert status["frame"]["tracks"] == []
            assert status["frame"]["yolo_detections"] == []
            assert status["frame"]["detection_stats"]["motion_tracks"] == 0
    finally:
        manager.stop()
        camera.stop()
        manager._model = previous_model
        manager._model_error = previous_error
        if not previous_ready:
            manager._model_ready.clear()


@pytest.mark.django_db(transaction=True)
def test_live_untracked_yolo_detection_is_displayed_but_not_scored():
    class UntrackedBoxes(list):
        id = None

    box = SimpleNamespace(
        id=None, xyxy=np.array([[100, 100, 180, 160]]),
        cls=np.array([2]), conf=np.array([0.8]),
    )
    fake_model = SimpleNamespace(
        track=lambda *args, **kwargs: [SimpleNamespace(
            boxes=UntrackedBoxes([box]), names={2: "car"},
        )], predictor=None,
    )
    scene = SceneConfigRecord.objects.create(
        scene_id="scene_untracked_yolo", source_id="live", version=1,
        data_json={"scene_id": "scene_untracked_yolo", "source_id": "live",
                   "reference_size": [640, 480], "roads": {}},
    )
    camera = DroidCamManager.get_instance()
    manager = LiveProcessingManager.get_instance()
    camera.connect("mock://droidcam")
    manager.stop()
    previous_model = manager._model
    previous_ready = manager._model_ready.is_set()
    try:
        manager._model = (fake_model, "cpu")
        manager._model_ready.set()
        with patch.object(manager, "prepare"):
            run_id = manager.start(scene, {"mode": "manual", "phase": "A_GREEN"})["run_id"]
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                status = manager.get_status()
                if status["status"] == "RUNNING" and status["frame"]:
                    break
                time.sleep(0.05)
            frame = status["frame"]
            assert frame["tracks"] == []
            assert frame["yolo_detections"] == [{
                "vehicle_type": "car", "class_confidence": 0.8,
                "bbox_xyxy": [100, 100, 180, 160],
            }]
            assert frame["detection_stats"]["yolo_detections"] == 1
            assert not ViolationEventRecord.objects.filter(rule_run_id=run_id).exists()
    finally:
        manager.stop()
        camera.stop()
        manager._model = previous_model
        if not previous_ready:
            manager._model_ready.clear()


@pytest.mark.django_db(transaction=True)
def test_live_vehicle_crossing_red_line_saves_current_frame_evidence(tmp_path):
    class FakeValue:
        def __init__(self, value):
            self.value = value

        def item(self):
            return self.value

        def tolist(self):
            return self.value

    class FakeBoxes(list):
        id = FakeValue(42)

    class FakeModel:
        predictor = None
        calls = 0

        def track(self, *args, **kwargs):
            y = (210, 230, 250, 270, 290)[min(self.calls, 4)]
            self.calls += 1
            box = SimpleNamespace(
                id=FakeValue(42), xyxy=[FakeValue([100, y - 40, 150, y])],
                cls=FakeValue(2), conf=FakeValue(0.9),
            )
            return [SimpleNamespace(boxes=FakeBoxes([box]), names={2: "car"})]

    scene = SceneConfigRecord.objects.create(
        scene_id="scene_live_red_crossing", source_id="live", version=1,
        data_json={
            "scene_id": "scene_live_red_crossing", "source_id": "live",
            "reference_size": [640, 480],
            "roads": {"A": {
                "name": "A", "signal_group": "A", "center_boundary": [],
                "direction_regions": [{
                    "id": "A1", "name": "A1", "polygon": [[0, 0], [300, 0], [300, 480], [0, 480]],
                    "allowed_direction": [0, 1],
                }],
                "stop_lines": [{"id": "stop_A1", "direction_region_id": "A1",
                                "line": [[0, 260], [300, 260]]}],
            }},
        },
    )
    camera = DroidCamManager.get_instance()
    manager = LiveProcessingManager.get_instance()
    camera.connect("mock://droidcam")
    manager.stop()
    previous_model = manager._model
    previous_error = manager._model_error
    previous_ready = manager._model_ready.is_set()
    fake_model = FakeModel()
    try:
        manager._model = (fake_model, "cpu")
        manager._model_error = None
        manager._model_ready.set()
        # Lỗi được tính theo timer: worker không được hỏi pha từ Arduino.
        with patch.object(manager, "prepare"), override_settings(MEDIA_ROOT=tmp_path),                 patch.object(ArduinoSignalService, "status", side_effect=AssertionError("Arduino polled")):
            run_id = manager.start(scene, {"mode": "manual", "phase": "B_GREEN"})["run_id"]
            deadline = time.monotonic() + 4
            event = None
            while time.monotonic() < deadline:
                event = ViolationEventRecord.objects.filter(
                    rule_run_id=run_id, rule_type="red_light",
                ).first()
                if event and manager.get_status()["event_count"] == 1:
                    break
                time.sleep(0.05)
            status_after = manager.get_status()
            assert event is not None, status_after
            assert event.track_id == 42
            # Live dùng min_frames=2 + smooth_alpha nhanh nên bắt cắt vạch y=260 ngay ở frame 4 (box đáy y=270).
            assert event.bbox_xyxy == [100, 230, 150, 270]
            assert (tmp_path / "evidence" / f"{event.event_id}_full.jpg").is_file()
            assert (tmp_path / "evidence" / f"{event.event_id}_crop.jpg").is_file()
            assert fake_model.calls >= 4
            assert status_after["event_count"] == 1
            live_event = next(item for item in status_after["live_violations"] if item["event_id"] == event.event_id)
            assert event.detected_at is not None and event.detected_at <= event.created_at
            assert live_event["detected_at"] == event.to_dict()["detected_at"]
            assert live_event["event_timestamp_ms"] == event.event_timestamp_ms
            assert "camera" in status_after
    finally:
        manager.stop()
        camera.stop()
        manager._model = previous_model
        manager._model_error = previous_error
        if not previous_ready:
            manager._model_ready.clear()


def test_signal_worker_makes_arduino_follow_timer():
    class FakeArduino:
        def __init__(self):
            self.commands = []

        def is_connected(self):
            return True

        def command(self, text):
            self.commands.append(text)
            if len(self.commands) == 2:
                raise ConnectionError("USB unplugged")

    manager = LiveProcessingManager()
    manager.status = "RUNNING"
    manager._start_monotonic_ms = int(time.monotonic() * 1000)
    manager.timeline = SignalTimeline(timeline_id="t", version=1, video_id="live", mode="live", changes=[])
    manager.signal_timer = LiveSignalTimer(manager.timeline, {"mode": "manual", "phase": "A_GREEN"})
    arduino = FakeArduino()
    with patch.object(ArduinoSignalService, "get_instance", return_value=arduino):
        thread = threading.Thread(target=manager._signal_worker, args=(manager._stop,), daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 2
            while not arduino.commands and time.monotonic() < deadline:
                time.sleep(0.01)
            manager.set_signal({"mode": "manual", "phase": "ALL_YELLOW"})
            while len(arduino.commands) < 3 and time.monotonic() < deadline:
                time.sleep(0.01)
        finally:
            manager._stop.set()
            thread.join(timeout=1)
    # A failed send is retried; the rule phase never depends on the Arduino.
    assert arduino.commands[:3] == ["MANUAL A_GREEN", "MANUAL ALL_YELLOW", "MANUAL ALL_YELLOW"]
    assert manager.signal_timer.phase == "ALL_YELLOW"
    assert manager.signal_warning == ""


@pytest.mark.django_db
def test_live_signal_apis_validate_and_block_arduino_override(client):
    manager = LiveProcessingManager.get_instance()
    bad = client.post("/api/live/phase/", data=json.dumps({"mode": "timed", "a_green": 999}),
                      content_type="application/json")
    assert bad.status_code == 400
    with patch.object(LiveProcessingManager, "is_running", return_value=True):
        blocked = client.post("/api/arduino/signal/", data=json.dumps({"action": "manual", "phase": "A_GREEN"}),
                              content_type="application/json")
    assert blocked.status_code == 409
    assert manager.set_signal({"mode": "manual", "phase": "A_GREEN"}) is False  # not running


@pytest.mark.django_db(transaction=True)
def test_both_yellow_keeps_yolo_running_without_evaluating_violations():
    class CountingModel:
        predictor = None
        calls = 0

        def track(self, *args, **kwargs):
            self.calls += 1
            return [SimpleNamespace(boxes=None, names={})]

    scene = SceneConfigRecord.objects.create(
        scene_id="scene_live_pause", source_id="live", version=1,
        data_json={"scene_id": "scene_live_pause", "source_id": "live", "reference_size": [640, 480], "roads": {}},
    )
    camera = DroidCamManager.get_instance()
    manager = LiveProcessingManager.get_instance()
    camera.connect("mock://droidcam")
    manager.stop()
    previous = (manager._model, manager._model_error, manager._model_ready.is_set())
    model = CountingModel()
    try:
        manager._model = (model, "cpu")
        manager._model_error = ""
        manager._model_ready.set()
        with patch.object(manager, "prepare"), patch.object(RuleEngine, "process_frame", return_value=[]) as evaluate:
            manager.start(scene, {"mode": "manual", "phase": "ALL_YELLOW"})
            deadline = time.monotonic() + 3
            while manager.get_status()["status"] != "RUNNING" and time.monotonic() < deadline:
                time.sleep(0.02)
            time.sleep(0.3)
            assert manager.get_status()["signal"]["paused"] is True
            assert model.calls > 0
            assert evaluate.call_count == 0
            manager.set_signal({"mode": "manual", "phase": "B_GREEN"})
            while evaluate.call_count == 0 and time.monotonic() < deadline:
                time.sleep(0.02)
            status = manager.get_status()
            assert evaluate.call_count > 0
            assert status["signal"]["phase"] == "B_GREEN" and status["signal"]["warming_up"] is False
    finally:
        manager.stop()
        camera.stop()
        manager._model, manager._model_error = previous[0], previous[1]
        if not previous[2]:
            manager._model_ready.clear()


def test_arduino_api_rejects_manual_both_red(client):
    response = client.post("/api/arduino/signal/", data=json.dumps({"action": "manual", "phase": "ALL_RED"}),
                           content_type="application/json")
    assert response.status_code == 400


@pytest.mark.django_db
def test_live_phase_api_rejects_remote_and_cross_origin(client):
    payload = json.dumps({"mode": "manual", "phase": "A_GREEN"})
    remote = client.post(
        "/api/live/phase/", data=payload, content_type="application/json",
        REMOTE_ADDR="10.0.0.7",
    )
    assert remote.status_code == 403
    assert remote.json()["error"] == "Control is local only"

    cross_origin = client.post(
        "/api/live/phase/", data=payload, content_type="application/json",
        HTTP_ORIGIN="http://evil.example",
    )
    assert cross_origin.status_code == 403
    assert cross_origin.json()["error"] == "Cross-origin control is forbidden"

    wrong_type = client.post(
        "/api/live/phase/", data=payload, content_type="text/plain",
    )
    assert wrong_type.status_code == 415


@pytest.mark.django_db
def test_save_event_does_not_require_reference_size_in_data_json(tmp_path):
    """Live evidence uses the scene reference_size argument, not data_json."""
    import numpy as np

    from monitor.models import RuleRunRecord

    SceneConfigRecord.objects.create(
        scene_id="scene_no_ref", source_id="live", version=1,
        data_json={"scene_id": "scene_no_ref", "source_id": "live", "roads": {}},
    )
    run = RuleRunRecord.objects.create(rule_run_id="live_no_ref_run")
    event = SimpleNamespace(
        event_id="ev_no_ref", event_timestamp_ms=1000, track_id=5,
        bbox_xyxy=[10, 10, 50, 50], rule_type="red_light", segment_id="seg0",
        vehicle_type="car", scene_config_version=1, signal_source="timer", reason="test",
    )
    frame = np.zeros((240, 320, 3), dtype=np.uint8)
    with override_settings(MEDIA_ROOT=tmp_path):
        created = LiveProcessingManager._save_event(event, frame, run, None)
    assert created is True
    assert ViolationEventRecord.objects.filter(event_id="ev_no_ref").exists()


def test_droidcam_rejects_invalid_mock_scheme():
    camera = DroidCamManager()
    with pytest.raises(ValueError):
        camera.connect("mock://unknown")


def test_live_get_status_advances_timer_directly():
    manager = LiveProcessingManager()
    manager.status = "RUNNING"
    manager._start_monotonic_ms = int(time.monotonic() * 1000) - 6000
    manager.timeline = SignalTimeline(timeline_id="t_adv", version=1, video_id="live", mode="live", changes=[])
    manager.signal_timer = LiveSignalTimer(
        manager.timeline,
        {
            "mode": "timed",
            "apply_mode": "immediate",
            "phases": [
                {"id": "A", "green": 5, "yellow": 2, "allRedAfter": 0},
                {"id": "B", "green": 5, "yellow": 2, "allRedAfter": 0},
            ],
            "green_a": 5, "yellow_a": 2, "all_red_after_a": 0,
            "green_b": 5, "yellow_b": 2, "all_red_after_b": 0,
        },
        now_ms=0,
    )
    status = manager.get_status()
    assert status["phase"] == "A_YELLOW"
    assert status["signal"]["phase"] == "A_YELLOW"


@pytest.mark.django_db
def test_live_stream_api_yields_mjpeg_frames(client):
    camera = DroidCamManager.get_instance()
    camera.connect("mock://droidcam")
    try:
        response = client.get("/api/live/stream/")
        assert response.status_code == 200
        assert response["Content-Type"].startswith("multipart/x-mixed-replace")
        first_chunk = next(response.streaming_content)
        assert b"--frame\r\nContent-Type: image/jpeg" in first_chunk
        response.close()
    finally:
        camera.stop()


@pytest.mark.django_db(transaction=True)
def test_live_direct_predict_displays_frame1_id_without_early_rule_trigger(tmp_path):
    """Chế độ predict trực tiếp: hiện nhãn ID:1 ngay ở Frame 1 nhưng RuleEngine chỉ chấm từ Frame 2."""
    class FakeVal:
        def __init__(self, v):
            self.v = v

        def item(self):
            return self.v

        def tolist(self):
            return self.v

    allow_frame2 = threading.Event()

    class FakeDirectModel:
        def __init__(self):
            self.calls = 0

        def predict(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 2:
                allow_frame2.wait(timeout=3)
            # Frame 1: xe ở y=230; Frame 2: tiến tới y=250 (trước vạch y=260); Frame 3+: cắt qua vạch y=290.
            y = 230 if self.calls == 1 else (250 if self.calls == 2 else 290)
            box = SimpleNamespace(
                id=None,
                xyxy=[FakeVal([100, y - 40, 150, y])],
                cls=FakeVal(2),
                conf=FakeVal(0.25),
            )
            return [SimpleNamespace(boxes=[box], names={2: "car"})]

    scene = SceneConfigRecord.objects.create(
        scene_id="scene_direct_frame1", source_id="live", version=1,
        data_json={
            "scene_id": "scene_direct_frame1", "source_id": "live",
            "reference_size": [640, 480],
            "roads": {"A": {
                "name": "A", "signal_group": "A", "center_boundary": [],
                "direction_regions": [{
                    "id": "A1", "name": "A1", "polygon": [[0, 0], [300, 0], [300, 480], [0, 480]],
                    "allowed_direction": [0, 1],
                }],
                "stop_lines": [{"id": "stop_A1", "direction_region_id": "A1", "line": [[0, 260], [300, 260]]}],
            }},
        },
    )
    camera = DroidCamManager.get_instance()
    manager = LiveProcessingManager.get_instance()
    camera.connect("mock://droidcam")
    manager.stop()
    prev = (manager._model, manager._model_error, manager._model_backend, manager._model_ready.is_set())
    fake_model = FakeDirectModel()
    try:
        manager._model = (fake_model, "cpu")
        manager._model_error = ""
        manager._model_backend = "onnx"
        manager._model_ready.set()
        with patch.object(manager, "prepare"), override_settings(MEDIA_ROOT=tmp_path):
            run_id = manager.start(scene, {"mode": "manual", "phase": "B_GREEN"})["run_id"]
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                st1 = manager.get_status()
                if st1["status"] == "RUNNING" and st1["frame"] and st1["frame"]["frame_index"] == 0:
                    break
                time.sleep(0.02)
            frame1_tracks = manager.get_status()["frame"]["tracks"]
            assert len(frame1_tracks) == 1
            assert frame1_tracks[0]["track_id"] == 1
            assert frame1_tracks[0]["confirmed"] is False
            assert manager.get_status()["live_violations"] == []

            allow_frame2.set()
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                st2 = manager.get_status()
                if st2["live_violations"] and st2["event_count"] == 1:
                    break
                time.sleep(0.03)
            assert len(manager.get_status()["live_violations"]) == 1
            assert ViolationEventRecord.objects.filter(rule_run_id=run_id, track_id=1).exists()
    finally:
        allow_frame2.set()
        manager.stop()
        camera.stop()
        manager._model, manager._model_error, manager._model_backend = prev[0], prev[1], prev[2]
        if not prev[3]:
            manager._model_ready.clear()


@pytest.mark.django_db(transaction=True)
def test_live_accepts_tabletop_proxy_classes_and_low_conf_car_inside_roi():
    """Live với ROI đã vẽ: chấp nhận cell phone/suitcase nhỏ gọn trong đường làm 'car' và car conf=0.15;
    từ chối proxy khổng lồ hoặc ngoài vùng đường."""
    class FakeVal:
        def __init__(self, v):
            self.v = v

        def item(self):
            return self.v

        def tolist(self):
            return self.v

    class FakeProxyModel:
        def predict(self, yolo_frame, *args, **kwargs):
            h, w = yolo_frame.shape[:2]
            boxes = [
                # 1) cell phone (67) cỡ xe mô hình, nằm gọn trong làn L -> ánh xạ thành car ID:1
                SimpleNamespace(id=None, xyxy=[FakeVal([60, 160, 105, 205])], cls=FakeVal(67), conf=FakeVal(0.35)),
                # 2) car (2) conf=0.15 (>= LIVE_NEW_TRACK_CONF=0.13) trong làn L -> gán ID:2
                SimpleNamespace(id=None, xyxy=[FakeVal([140, 220, 185, 265])], cls=FakeVal(2), conf=FakeVal(0.15)),
                # 3) cell phone quá lớn (> 10% ROI) -> từ chối
                SimpleNamespace(id=None, xyxy=[FakeVal([0, 0, int(w * 0.5), int(h * 0.5)])], cls=FakeVal(67), conf=FakeVal(0.80)),
                # 4) cell phone nằm ngoài vùng chữ L (góc trên-phải của ROI trống: x in [350..420], y in [30..75]) -> từ chối
                SimpleNamespace(id=None, xyxy=[FakeVal([350, 30, 420, 75])], cls=FakeVal(67), conf=FakeVal(0.60)),
            ]
            return [SimpleNamespace(boxes=boxes, names={2: "car", 67: "cell phone"})]

    scene = SceneConfigRecord.objects.create(
        scene_id="scene_proxy_test", source_id="live", version=1,
        data_json={
            "scene_id": "scene_proxy_test", "source_id": "live",
            "reference_size": [640, 480],
            "roads": {"A": {
                "name": "A", "signal_group": "A", "center_boundary": [],
                "direction_regions": [{
                    "id": "A1", "name": "A1",
                    "polygon": [[40, 40], [240, 40], [240, 200], [580, 200], [580, 440], [40, 440]],
                    "allowed_direction": [0, 1],
                }],
                "stop_lines": [],
            }},
        },
    )
    camera = DroidCamManager.get_instance()
    manager = LiveProcessingManager.get_instance()
    camera.connect("mock://droidcam")
    manager.stop()
    prev = (manager._model, manager._model_error, manager._model_backend, manager._model_ready.is_set())
    try:
        manager._model = (FakeProxyModel(), "cpu")
        manager._model_error = ""
        manager._model_backend = "onnx"
        manager._model_ready.set()
        with patch.object(manager, "prepare"):
            manager.start(scene, {"mode": "manual", "phase": "A_GREEN"})
            deadline = time.monotonic() + 3
            st = None
            while time.monotonic() < deadline:
                st = manager.get_status()
                if st["status"] == "RUNNING" and st["frame"] and st["frame"]["tracks"]:
                    break
                time.sleep(0.03)
            assert st and st["frame"]
            tracks = st["frame"]["tracks"]
            assert len(tracks) == 2
            assert all(t["vehicle_type"] == "car" for t in tracks)
            assert [t["track_id"] for t in tracks] == [1, 2]
            assert st["frame"]["detection_stats"]["rejected_boxes"] >= 1
    finally:
        manager.stop()
        camera.stop()
        manager._model, manager._model_error, manager._model_backend = prev[0], prev[1], prev[2]
        if not prev[3]:
            manager._model_ready.clear()


@pytest.mark.django_db(transaction=True)
def test_live_vetoes_non_vehicle_objects_and_flat_phone_while_keeping_real_cars():
    """Live đường trắng: giữ 2 xe thật (1 YOLO car + 1 xe bạc từ surface), chặn sạch chai nước, bàn tay và điện thoại phẳng."""
    import cv2
    import numpy as np

    class FakeVal:
        def __init__(self, v):
            self.v = v

        def item(self):
            return self.v

        def tolist(self):
            return self.v

    # Tạo frame sa bàn giấy trắng 800x480
    bright_frame = np.full((480, 800, 3), 215, dtype=np.uint8)
    # Vẽ hàm tạo xe mô hình chi tiết
    def draw_car(img, x1, y1, x2, y2, body_bgr, accent_bgr):
        w, h = x2 - x1, y2 - y1
        patch = np.full((h, w, 3), body_bgr, dtype=np.uint8)
        cv2.rectangle(patch, (max(2, w // 6), max(2, h // 6)), (max(4, 5 * w // 6), max(4, 5 * h // 6)), (30, 35, 40), 2)
        patch[max(2, h // 4):max(4, 3 * h // 4), max(2, w // 4):max(4, 3 * w // 4)] = accent_bgr
        for row in range(max(3, h // 5), max(4, 4 * h // 5), 6):
            cv2.line(patch, (max(2, w // 6), row), (max(4, 5 * w // 6), row), (20, 25, 30), 1)
        for col in range(max(3, w // 5), max(4, 4 * w // 5), 8):
            cv2.line(patch, (col, max(2, h // 6)), (col, max(4, 5 * h // 6)), (240, 240, 240), 1)
        img[y1:y2, x1:x2] = patch

    # 1) Xe thật YOLO bắt: [300, 90, 365, 160]
    draw_car(bright_frame, 300, 90, 365, 160, (30, 30, 35), (85, 95, 110))
    # 2) Xe trắng-bạc YOLO bỏ sót (surface phải bắt): [600, 210, 685, 258]
    draw_car(bright_frame, 600, 210, 685, 258, (175, 178, 182), (80, 90, 100))
    # 3) Chai nước (YOLO báo bottle 0.60, dù vẽ chi tiết bên trong vẫn phải bị veto): [100, 205, 185, 258]
    draw_car(bright_frame, 100, 205, 185, 258, (50, 130, 210), (235, 235, 235))
    # 4) Bàn tay (YOLO báo person 0.40 + màu da): [300, 330, 410, 415]
    bright_frame[330:415, 300:410] = (135, 165, 205)
    # 5) Điện thoại thật đen phẳng (YOLO báo cell phone 0.70): [440, 205, 535, 260]
    bright_frame[205:260, 440:535] = (25, 25, 28)

    # ROI bao toàn bộ [60..740, 40..440] + margin 8% -> gần như full frame; tính toạ độ theo roi_rect thực tế
    scene = SceneConfigRecord.objects.create(
        scene_id="scene_veto_test", source_id="live", version=1,
        data_json={
            "scene_id": "scene_veto_test", "source_id": "live",
            "reference_size": [800, 480],
            "roads": {
                "A": {
                    "name": "A", "signal_group": "A", "center_boundary": [],
                    "direction_regions": [{
                        "id": "A1", "name": "A1",
                        "polygon": [[250, 40], [450, 40], [450, 440], [250, 440]],
                        "allowed_direction": [0, 1],
                    }],
                    "stop_lines": [],
                },
                "B": {
                    "name": "B", "signal_group": "B", "center_boundary": [],
                    "direction_regions": [{
                        "id": "B1", "name": "B1",
                        "polygon": [[60, 180], [740, 180], [740, 300], [60, 300]],
                        "allowed_direction": [1, 0],
                    }],
                    "stop_lines": [],
                },
            },
        },
    )

    from monitor.services.input_optimizer import roi_rect, scene_polygons, yolo_input_size
    from src.traffic_monitor.traffic_rules.schemas import SceneConfig

    polys = scene_polygons(SceneConfig.from_dict(scene.to_dict()), [800, 480])
    rx1, ry1, rx2, ry2 = roi_rect(polys, [800, 480])
    yw, yh = yolo_input_size(rx2 - rx1, ry2 - ry1)

    def to_yolo(box):
        sx, sy = yw / (rx2 - rx1), yh / (ry2 - ry1)
        return [(box[0] - rx1) * sx, (box[1] - ry1) * sy, (box[2] - rx1) * sx, (box[3] - ry1) * sy]

    class FakeVetoModel:
        def predict(self, yolo_frame, *args, **kwargs):
            boxes = [
                SimpleNamespace(id=None, xyxy=[FakeVal(to_yolo([300, 90, 365, 160]))], cls=FakeVal(2), conf=FakeVal(0.75)),
                SimpleNamespace(id=None, xyxy=[FakeVal(to_yolo([100, 205, 185, 258]))], cls=FakeVal(39), conf=FakeVal(0.60)),
                SimpleNamespace(id=None, xyxy=[FakeVal(to_yolo([300, 330, 410, 415]))], cls=FakeVal(0), conf=FakeVal(0.40)),
                SimpleNamespace(id=None, xyxy=[FakeVal(to_yolo([440, 205, 535, 260]))], cls=FakeVal(67), conf=FakeVal(0.70)),
            ]
            return [SimpleNamespace(boxes=boxes, names={0: "person", 2: "car", 39: "bottle", 67: "cell phone"})]

    class FakeBrightCamera:
        def __init__(self, frame):
            self._lock = threading.Lock()
            self.latest_frame = frame
            self.latest_timestamp_ms = int(time.time() * 1000)

        def get_status(self):
            return {"connected": True}

        def tick(self):
            with self._lock:
                self.latest_timestamp_ms = int(time.time() * 1000)

    fake_cam = FakeBrightCamera(bright_frame)
    manager = LiveProcessingManager.get_instance()
    manager.stop()
    prev = (manager._model, manager._model_error, manager._model_backend, manager._model_ready.is_set())
    try:
        manager._model = (FakeVetoModel(), "cpu")
        manager._model_error = ""
        manager._model_backend = "onnx"
        manager._model_ready.set()
        with patch.object(manager, "prepare"), patch.object(DroidCamManager, "get_instance", return_value=fake_cam):
            manager.start(scene, {"mode": "manual", "phase": "A_GREEN"})
            deadline = time.monotonic() + 3
            st = None
            while time.monotonic() < deadline:
                fake_cam.tick()
                time.sleep(0.03)
                st = manager.get_status()
                if st["status"] == "RUNNING" and st["frame"] and st["frame"]["frame_index"] >= 3:
                    break
            assert st and st["frame"]
            tracks = st["frame"]["tracks"]
            stats = st["frame"]["detection_stats"]
            # Đúng 2 xe thật (1 car YOLO + 1 xe bạc surface), 3 vật lạ đều bị chặn sạch!
            assert len(tracks) == 2
            assert stats["veto_boxes"] >= 3
            assert stats["surface_detections"] == 1
            xs = sorted((t["bbox_xyxy"][0] + t["bbox_xyxy"][2]) // 2 for t in tracks)
            assert 300 <= xs[0] <= 370 and 600 <= xs[1] <= 690
    finally:
        manager.stop()
        manager._model, manager._model_error, manager._model_backend = prev[0], prev[1], prev[2]
        if not prev[3]:
            manager._model_ready.clear()


@pytest.mark.django_db
def test_live_worker_uses_ground_point_not_bbox_center():
    """Live RuleEngine must evaluate ground_point_xy (Method 1) without bbox_center fallback."""
    scene = SceneConfigRecord.objects.create(
        scene_id="live_gp_cfg",
        version=1,
        source_id="live",
        data_json={
            "scene_id": "live_gp_cfg",
            "version": 1,
            "source_id": "live",
            "reference_size": [640, 480],
            "intersection_polygon": [],
            "roads": {},
        },
    )
    captured_kwargs = {}
    orig_init = RuleEngine.__init__

    def spy_init(self, *args, **kwargs):
        captured_kwargs.update(kwargs)
        return orig_init(self, *args, **kwargs)

    stop_event = threading.Event()
    stop_event.set()
    manager = LiveProcessingManager()
    manager._model = None
    manager._model_ready.set()
    timeline = SignalTimeline(timeline_id="tl_gp", version=1, video_id="live", mode="live", changes=[])
    fake_camera = SimpleNamespace(get_status=lambda: {"connected": True})

    with patch.object(RuleEngine, "__init__", spy_init):
        manager._worker("run_gp_check", scene, fake_camera, timeline, stop_event)

    assert captured_kwargs["wrong_way_use_bbox_center"] is False
    assert captured_kwargs["wrong_way_center_fallback"] is False
    assert captured_kwargs["lane_use_bbox_center"] is False
    assert captured_kwargs["lane_center_fallback"] is False



def _scene_for_recovery_test(name):
    return SceneConfigRecord.objects.create(
        scene_id=name, source_id="live", version=1,
        data_json={"scene_id": name, "source_id": "live", "reference_size": [640, 480], "roads": {}},
    )


@pytest.mark.django_db(transaction=True)
def test_live_transient_inference_error_recovers_in_same_run():
    """Một lần suy luận lỗi rồi thành công: cảnh báo tự hết, box/ID trở lại, không sửa model."""
    class FakeVal:
        def __init__(self, v):
            self.v = v

        def item(self):
            return self.v

        def tolist(self):
            return self.v

    gate = threading.Event()
    second_seen = threading.Event()

    class FlakyModel:
        predictor = None

        def __init__(self):
            self.calls = 0

        def predict(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("transient inference failure")
            if self.calls == 2:
                second_seen.set()
                gate.wait(timeout=3)
            box = SimpleNamespace(
                id=None, xyxy=[FakeVal([100, 100, 180, 160])], cls=FakeVal(2), conf=FakeVal(0.8),
            )
            return [SimpleNamespace(boxes=[box], names={2: "car"})]

    scene = _scene_for_recovery_test("scene_flaky_inference")
    camera = DroidCamManager.get_instance()
    manager = LiveProcessingManager.get_instance()
    camera.connect("mock://droidcam")
    manager.stop()
    prev = (manager._model, manager._model_error, manager._model_backend, manager._model_ready.is_set())
    try:
        manager._model = (FlakyModel(), "cpu")
        manager._model_error = ""
        manager._model_backend = "onnx"
        manager._model_ready.set()
        with patch.object(manager, "prepare"):
            run_id = manager.start(scene, {"mode": "manual", "phase": "A_GREEN"})["run_id"]
            assert second_seen.wait(timeout=3)
            while_gate = manager.get_status()
            assert while_gate["run_id"] == run_id
            assert while_gate["status"] == "RUNNING"
            assert "Lỗi suy luận tạm thời (1/" in while_gate["detector_warning"]
            assert while_gate["model_loaded"] is True
            assert while_gate["frame"]["tracks"] == []
            gate.set()
            deadline = time.monotonic() + 3
            st = while_gate
            while time.monotonic() < deadline:
                st = manager.get_status()
                if not st["detector_warning"] and st["frame"] and st["frame"]["tracks"]:
                    break
                time.sleep(0.02)
            assert st["run_id"] == run_id
            assert st["detector_warning"] == ""
            assert st["model_loaded"] is True
            assert any(t["track_id"] == 1 for t in st["frame"]["tracks"])
            assert not ViolationEventRecord.objects.filter(rule_run_id=run_id).exists()
    finally:
        gate.set()
        manager.stop()
        camera.stop()
        manager._model, manager._model_error, manager._model_backend = prev[0], prev[1], prev[2]
        if not prev[3]:
            manager._model_ready.clear()


@pytest.mark.django_db(transaction=True)
def test_live_repeated_inference_errors_stop_after_limit_and_new_session_resumes():
    """Lỗi liên tiếp dừng đúng sau giới hạn lần thử, giữ model, phiên mới thử lại."""
    class AlwaysFailModel:
        predictor = None

        def __init__(self):
            self.calls = 0
            self.fail = True

        def predict(self, *args, **kwargs):
            self.calls += 1
            if self.fail:
                raise RuntimeError("gpu gone")
            return [SimpleNamespace(boxes=None, names={})]

    scene = _scene_for_recovery_test("scene_always_fail_inference")
    camera = DroidCamManager.get_instance()
    manager = LiveProcessingManager.get_instance()
    camera.connect("mock://droidcam")
    manager.stop()
    prev = (manager._model, manager._model_error, manager._model_backend, manager._model_ready.is_set())
    model = AlwaysFailModel()
    try:
        manager._model = (model, "cpu")
        manager._model_error = ""
        manager._model_backend = "onnx"
        manager._model_ready.set()
        with patch.object(manager, "prepare"):
            run_id = manager.start(scene, {"mode": "manual", "phase": "A_GREEN"})["run_id"]
            deadline = time.monotonic() + 4
            status = manager.get_status()
            while time.monotonic() < deadline:
                status = manager.get_status()
                if "Nhận diện lỗi liên tiếp" in status["detector_warning"]:
                    break
                time.sleep(0.02)
            assert status["run_id"] == run_id
            assert "Nhận diện lỗi liên tiếp" in status["detector_warning"]
            assert "khởi động lại nhận diện" in status["detector_warning"]
            assert status["model_loaded"] is True
            assert isinstance(manager._model, tuple)
            assert model.calls == INFERENCE_MAX_CONSECUTIVE_FAILURES
            time.sleep(0.25)
            assert model.calls == INFERENCE_MAX_CONSECUTIVE_FAILURES  # đã dừng thử, không nạp lại theo khung
            manager.stop()
            assert manager.get_status()["status"] == "IDLE"

            # Phiên mới được phép thử lại; model nay trả 0 xe hợp lệ -> cảnh báo hết.
            model.fail = False
            run2 = manager.start(scene, {"mode": "manual", "phase": "A_GREEN"})["run_id"]
            assert run2 != run_id
            deadline = time.monotonic() + 3
            st2 = manager.get_status()
            while time.monotonic() < deadline:
                st2 = manager.get_status()
                if st2["status"] == "RUNNING" and st2["frame"] and st2["detector_warning"] == "":
                    break
                time.sleep(0.02)
            assert st2["run_id"] == run2
            assert st2["detector_warning"] == ""
            assert model.calls > INFERENCE_MAX_CONSECUTIVE_FAILURES  # phiên mới không bị khóa bởi lần dừng cũ
    finally:
        manager.stop()
        camera.stop()
        manager._model, manager._model_error, manager._model_backend = prev[0], prev[1], prev[2]
        if not prev[3]:
            manager._model_ready.clear()


@pytest.mark.django_db(transaction=True)
def test_live_post_processing_error_reports_step_and_keeps_model():
    """Lỗi sau suy luận: giữ model, log/cảnh báo nêu đúng bước lỗi, không tắt nhận diện."""
    class FakeVal:
        def __init__(self, v):
            self.v = v

        def item(self):
            return self.v

        def tolist(self):
            return self.v

    class BrokenNamesModel:
        predictor = None

        def __init__(self):
            self.calls = 0

        def predict(self, *args, **kwargs):
            self.calls += 1
            box = SimpleNamespace(
                id=None, xyxy=[FakeVal([100, 100, 180, 160])], cls=FakeVal(2), conf=FakeVal(0.8),
            )
            # names thiếu class 2: lỗi KeyError trong bước collect_boxes.
            return [SimpleNamespace(boxes=[box], names={})]

    scene = _scene_for_recovery_test("scene_post_error")
    camera = DroidCamManager.get_instance()
    manager = LiveProcessingManager.get_instance()
    camera.connect("mock://droidcam")
    manager.stop()
    prev = (manager._model, manager._model_error, manager._model_backend, manager._model_ready.is_set())
    model = BrokenNamesModel()
    try:
        manager._model = (model, "cpu")
        manager._model_error = ""
        manager._model_backend = "onnx"
        manager._model_ready.set()
        with patch.object(manager, "prepare"):
            run_id = manager.start(scene, {"mode": "manual", "phase": "A_GREEN"})["run_id"]
            deadline = time.monotonic() + 3
            status = manager.get_status()
            while time.monotonic() < deadline:
                status = manager.get_status()
                if "Lỗi xử lý sau suy luận" in status["detector_warning"]:
                    break
                time.sleep(0.02)
            assert status["run_id"] == run_id
            assert "Lỗi xử lý sau suy luận tại bước collect_boxes" in status["detector_warning"]
            assert status["model_loaded"] is True
            assert isinstance(manager._model, tuple)  # không xóa model vì lỗi hậu xử lý
            assert not ViolationEventRecord.objects.filter(rule_run_id=run_id).exists()
    finally:
        manager.stop()
        camera.stop()
        manager._model, manager._model_error, manager._model_backend = prev[0], prev[1], prev[2]
        if not prev[3]:
            manager._model_ready.clear()


THREE_PHASE_SIGNAL = {
    "mode": "timed",
    "apply_mode": "restart",
    "phases": [
        {"id": "A", "green": 10, "yellow": 2, "allRedAfter": 2},
        {"id": "B", "green": 8, "yellow": 2, "allRedAfter": 1},
        {"id": "C", "green": 6, "yellow": 2, "allRedAfter": 3},
    ],
}


@pytest.mark.django_db(transaction=True)
def test_live_apis_reject_non_ab_phase_array_without_touching_session(client):
    camera = DroidCamManager.get_instance()
    camera.connect("mock://droidcam")
    scene = SceneConfigRecord.objects.create(
        scene_id="scene_ab_guard", source_id="live", version=1,
        data_json={
            "scene_id": "scene_ab_guard", "source_id": "live",
            "reference_size": [640, 480], "roads": {},
        },
    )
    manager = LiveProcessingManager.get_instance()
    manager.stop()
    try:
        with patch.object(manager, "prepare"), patch.object(LiveProcessingManager, "_worker"):
            started = client.post(
                "/api/live/processing/",
                data=json.dumps({
                    "scene_config_id": scene.scene_id,
                    "signal": {"mode": "manual", "phase": "A_GREEN"},
                }),
                content_type="application/json",
            )
            assert started.status_code == 202, started.content
            run_id = started.json()["run_id"]
            phase_before = manager.signal_timer.phase

            bad_phase = client.post(
                "/api/live/phase/", data=json.dumps(THREE_PHASE_SIGNAL),
                content_type="application/json",
            )
            assert bad_phase.status_code == 400
            assert manager.signal_timer.phase == phase_before

            bad_start = client.post(
                "/api/live/processing/",
                data=json.dumps({"scene_config_id": scene.scene_id, "signal": THREE_PHASE_SIGNAL}),
                content_type="application/json",
            )
            assert bad_start.status_code == 400
            assert manager.run_id == run_id
            assert manager.signal_timer.phase == phase_before
    finally:
        manager.stop()
        camera.stop()


@pytest.mark.django_db
def test_scene_save_and_event_review_require_local_json(client):
    payload = json.dumps({"source_id": "live", "scene_id": "s_local", "roads": {}})
    remote = client.post(
        "/api/scene-configs/", data=payload, content_type="application/json",
        REMOTE_ADDR="10.0.0.7",
    )
    assert remote.status_code == 403
    remote_review = client.post(
        "/api/events/whatever/review/", data=json.dumps({"review_status": "confirmed"}),
        content_type="application/json", REMOTE_ADDR="10.0.0.7",
    )
    assert remote_review.status_code == 403

    wrong_type = client.post("/api/scene-configs/", data=payload, content_type="text/plain")
    assert wrong_type.status_code == 415
    wrong_type_review = client.post(
        "/api/events/whatever/review/", data=json.dumps({"review_status": "confirmed"}),
        content_type="text/plain",
    )
    assert wrong_type_review.status_code == 415


@pytest.mark.parametrize(("connected", "expected_phase", "a_remaining"), [
    (False, "A_GREEN", 25000),
    (True, "B_YELLOW", 5000),
])
def test_live_apply_now_uses_handoff_only_with_arduino(client, connected, expected_phase, a_remaining):
    manager = LiveProcessingManager()
    manager.status = "RUNNING"
    manager.timeline = SignalTimeline(timeline_id="live_handoff", version=1, video_id="live", mode="live", changes=[])
    manager.signal_timer = LiveSignalTimer(manager.timeline, {"mode": "manual", "phase": "B_GREEN"})
    config = {
        "mode": "timed", "apply_mode": "restart",
        "green_a": 25, "yellow_a": 3, "all_red_after_a": 2,
        "green_b": 29, "yellow_b": 3, "all_red_after_b": 2,
    }
    fake_arduino = SimpleNamespace(is_connected=lambda: connected)
    with (
        patch.object(LiveProcessingManager, "get_instance", return_value=manager),
        patch.object(ArduinoSignalService, "get_instance", return_value=fake_arduino),
        patch.object(manager, "_run_ms", return_value=5000),
    ):
        response = client.post("/api/live/phase/", data=config, content_type="application/json")
    assert response.status_code == 200
    state = response.json()
    assert state["phase"] == expected_phase
    assert state["roads"]["A"]["remaining_ms"] == a_remaining
    assert state["derived"]["total_cycle_sec"] == 64
    assert state["derived"]["red_a"] == 36
    assert state["derived"]["red_b"] == 32
    if not connected:
        assert manager.timeline.get_phase_at(4999) == "B_GREEN"
        assert manager.timeline.get_phase_at(5000) == "A_GREEN"
        assert manager.signal_timer.advance(33000) == ["A_YELLOW", "ALL_RED_AFTER_A"]
