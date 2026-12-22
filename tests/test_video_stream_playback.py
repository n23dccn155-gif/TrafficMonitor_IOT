import json
import time
from types import SimpleNamespace
from unittest.mock import patch

import cv2
import numpy as np
import pytest
from django.test import override_settings

from monitor.models import SceneConfigRecord, ViolationEventRecord
from monitor.services.arduino_signal_service import ArduinoSignalService
from monitor.services.live_processing_service import LiveProcessingManager
from monitor.services.video_stream_service import VideoStreamSource


def _write_test_mp4(path, frame_count: int = 24, fps: float = 12.0, width: int = 320, height: int = 240):
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(str(path), fourcc, fps, (width, height))
    assert writer.isOpened(), f"Could not create test MP4 at {path}"
    for i in range(frame_count):
        # Encode frame index into top-left pixel block so tests can verify seek positions.
        frame = np.full((height, width, 3), 240, dtype=np.uint8)
        cv2.rectangle(frame, (0, 0), (40, 40), (min(255, i * 10), 40, 40), -1)
        x = 60 + i * 5
        cv2.rectangle(frame, (x, 90), (x + 50, 140), (20, 20, 220), -1)
        writer.write(frame)
    writer.release()
    return path


def _sample_scene(source_id: str = "demo.mp4", scene_id: str = "scene_demo.mp4"):
    return {
        "scene_id": scene_id,
        "source_id": source_id,
        "reference_size": [320, 240],
        "intersection_polygon": [[120, 80], [200, 80], [200, 160], [120, 160]],
        "roads": {
            "A": {
                "road_polygon": [[120, 0], [200, 0], [200, 240], [120, 240]],
                "center_boundary": [[160, 10], [160, 230]],
                "direction_regions": [
                    {"id": "A1", "polygon": [[120, 0], [160, 0], [160, 240], [120, 240]], "allowed_direction": [0, 1]},
                    {"id": "A2", "polygon": [[160, 0], [200, 0], [200, 240], [160, 240]], "allowed_direction": [0, -1]},
                ],
                "stop_lines": [
                    {"id": "stop_A1", "line": [[122, 80], [158, 80]], "direction_region": "A1"},
                    {"id": "stop_A2", "line": [[162, 160], [198, 160]], "direction_region": "A2"},
                ],
            }
        },
    }


def _fake_yolo_result(boxes_xyxy: list[list[float]], cls_id: int = 2, conf: float = 0.85):
    class _Scalar:
        def __init__(self, value):
            self._v = value

        def item(self):
            return self._v

    class _XYXY:
        def __init__(self, coords):
            self._coords = coords

        def tolist(self):
            return list(self._coords)

    class _Box:
        def __init__(self, coords):
            self.xyxy = [_XYXY(coords)]
            self.cls = _Scalar(cls_id)
            self.conf = _Scalar(conf)
            self.id = None

    return SimpleNamespace(
        boxes=[_Box(b) for b in boxes_xyxy],
        names={2: "car", 3: "motorcycle", 5: "bus", 7: "truck"},
    )


def test_video_stream_source_pause_seek_restart_and_eof(tmp_path):
    mp4 = _write_test_mp4(tmp_path / "sample.mp4", frame_count=12, fps=12.0)
    source = VideoStreamSource()
    try:
        with override_settings(DATA_RAW_DIR=tmp_path):
            state = source.open(mp4.name, start_paused=True)
            assert state["filename"] == "sample.mp4"
            assert state["paused"] is True
            assert state["duration_ms"] > 0
            assert source.get_status()["connected"] is True

            # Paused frame remains valid even with tight max_age_ms
            with source._lock:
                source.latest_timestamp_ms = int(time.time() * 1000) - 10_000
            jpeg, seq1 = source.get_latest_jpeg_with_ts(max_age_ms=2000)
            assert jpeg is not None and len(jpeg) > 100
            assert seq1 >= 1

            # Seeking while paused decodes the target frame and bumps seek_epoch
            sought = source.seek(500)
            assert sought["seek_epoch"] == 1
            assert sought["paused"] is True
            assert sought["current_ms"] >= 400
            _, seq2 = source.get_latest_jpeg_with_ts()
            assert seq2 > seq1

            # Seeking to end & resuming plays to EOF cleanly, then resume auto-restarts
            source.seek(sought["duration_ms"])
            source.resume()
            deadline = time.monotonic() + 1.5
            while time.monotonic() < deadline and not source.get_playback_state()["ended"]:
                time.sleep(0.03)
            eof_state = source.get_playback_state()
            assert eof_state["ended"] is True
            assert eof_state["paused"] is True
            assert source.get_status()["connected"] is True

            # Calling resume() after EOF automatically restarts from 0ms
            restarted = source.resume()
            assert restarted["ended"] is False
            assert restarted["paused"] is False
            assert restarted["current_ms"] <= 200
            assert restarted["seek_epoch"] > eof_state["seek_epoch"]

            # Path traversal is blocked
            with pytest.raises(PermissionError):
                source.open("../outside.mp4")
    finally:
        source.stop()


@pytest.mark.django_db(transaction=True)
def test_live_manager_mp4_mode_monotonic_ids_across_seek_and_no_red_light(tmp_path):
    mp4 = _write_test_mp4(tmp_path / "tabletop.mp4", frame_count=30, fps=10.0)
    scene_data = _sample_scene(source_id=mp4.name, scene_id=f"scene_{mp4.name}")
    scene = SceneConfigRecord.objects.create(
        scene_id=scene_data["scene_id"],
        source_id=mp4.name,
        version=1,
        data_json=scene_data,
    )

    class FakeModel:
        def __init__(self):
            self.calls = 0

        def predict(self, img, **kwargs):
            self.calls += 1
            h, w = img.shape[:2]
            # Place a single car inside Road A1 (left half of ROI)
            return [_fake_yolo_result([[w * 0.12, h * 0.25, w * 0.36, h * 0.45]])]

    manager = LiveProcessingManager()
    fake_model = FakeModel()
    manager._model = (fake_model, "cpu")
    manager._model_backend = "onnx"
    manager._model_ready.set()

    try:
        with override_settings(DATA_RAW_DIR=tmp_path), \
                patch.object(manager, "prepare"), \
                patch.object(ArduinoSignalService, "command") as arduino_cmd:
            status = manager.start(scene, signal_config=None, source_mode="mp4", video_filename=mp4.name)
            assert status["source_type"] == "mp4"
            assert status["run_id"].startswith("mp4live_")
            assert status["playback"]["filename"] == mp4.name
            assert status["phase"] == "UNKNOWN"

            deadline = time.monotonic() + 2.5
            first_tracks = []
            while time.monotonic() < deadline:
                cur = manager.get_status()
                if cur["status"] == "RUNNING" and cur["frame"] and cur["frame"]["tracks"]:
                    first_tracks = cur["frame"]["tracks"]
                    first_seg = cur["frame"]["segment_id"]
                    break
                time.sleep(0.03)
            assert first_tracks, f"MP4-as-Live must assign vehicle ID immediately; status={manager.get_status()}"
            first_id = first_tracks[0]["track_id"]

            # Pause and seek: segment_id must advance and track_id must stay monotonically higher (no collision)
            source = manager.get_active_frame_source()
            source.pause()
            source.seek(1200)
            deadline = time.monotonic() + 2.5
            second_tracks = []
            second_seg = first_seg
            while time.monotonic() < deadline:
                cur = manager.get_status()
                if cur["frame"] and cur["frame"]["segment_id"] != first_seg and cur["frame"]["tracks"]:
                    second_tracks = cur["frame"]["tracks"]
                    second_seg = cur["frame"]["segment_id"]
                    assert cur["frame"]["paused"] is True
                    break
                time.sleep(0.03)
            assert second_seg != first_seg
            assert second_tracks
            assert second_tracks[0]["track_id"] > first_id
            arduino_cmd.assert_not_called()
    finally:
        manager.stop()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("phase", "expected_red"), [("A_GREEN", 0), ("B_GREEN", 1)])
def test_mp4_crossing_is_scored_against_web_signal(tmp_path, phase, expected_red):
    mp4 = _write_test_mp4(tmp_path / "stop_line.mp4", frame_count=10, fps=10)
    data = _sample_scene(mp4.name, "mp4_web_signal")
    data["roads"]["A"]["signal_group"] = "A"
    data["roads"]["A"]["stop_lines"][0]["direction_region_id"] = "A1"
    scene = SceneConfigRecord.objects.create(
        scene_id=data["scene_id"], source_id=mp4.name, version=1, data_json=data,
    )
    manager = LiveProcessingManager()
    manager._model = (object(), "cpu")
    manager._model_ready.set()

    def moving_tracks(_result, _direct, _size, _roi, _polygons, _image, timestamp_ms, *_):
        y = min(120, 35 + timestamp_ms // 5)
        return [{
            "track_id": 17, "vehicle_type": "car", "confirmed": True,
            "track_quality": "confirmed", "observation_kind": "detection",
            "class_confidence": 0.95, "bbox_xyxy": [126, y - 28, 154, y],
            "ground_point_xy": [140, y], "trajectory_xy": [],
        }], [], {}

    try:
        with (
            override_settings(DATA_RAW_DIR=tmp_path, MEDIA_ROOT=tmp_path),
            patch.object(manager, "prepare"),
            patch.object(manager, "_run_model_inference", return_value=(None, 1, True, (320, 240))),
            patch.object(manager, "_extract_frame_tracks", side_effect=moving_tracks),
            patch.object(ArduinoSignalService, "command") as arduino_cmd,
        ):
            start = manager.start(
                scene, {"mode": "manual", "phase": phase}, source_mode="mp4", video_filename=mp4.name,
            )
            assert start["phase"] == phase
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                frame = manager.get_status()["frame"] or {}
                if frame.get("video_timestamp_ms", 0) >= 800:
                    break
                time.sleep(0.02)
            else:
                pytest.fail(f"Không xử lý đến cuối clip: {manager.get_status()}")
            manager.stop()
            events = ViolationEventRecord.objects.filter(rule_run_id=start["run_id"], rule_type="red_light")
            assert events.count() == expected_red
            if expected_red:
                event = events.get()
                assert event.signal_source == "web_signal_mp4"
                assert 200 <= event.event_timestamp_ms <= 500
                assert "ca thử theo đèn web" not in event.reason
            arduino_cmd.assert_not_called()
    finally:
        manager.stop()


def test_mp4_duplicate_event_dedup_helper():
    ev1 = SimpleNamespace(rule_type="wrong_way", event_timestamp_ms=5000, bbox_xyxy=[100, 100, 160, 160])
    ev2_same = SimpleNamespace(rule_type="wrong_way", event_timestamp_ms=5900, bbox_xyxy=[110, 105, 170, 165])
    ev3_far_time = SimpleNamespace(rule_type="wrong_way", event_timestamp_ms=9500, bbox_xyxy=[100, 100, 160, 160])
    ev4_other_rule = SimpleNamespace(rule_type="lane_encroachment", event_timestamp_ms=5100, bbox_xyxy=[100, 100, 160, 160])
    ev5_far_space = SimpleNamespace(rule_type="wrong_way", event_timestamp_ms=5100, bbox_xyxy=[400, 300, 460, 360])

    fps = [(ev1.rule_type, ev1.event_timestamp_ms, list(ev1.bbox_xyxy))]
    assert LiveProcessingManager._is_duplicate_mp4_event(ev2_same, fps) is True
    assert LiveProcessingManager._is_duplicate_mp4_event(ev3_far_time, fps) is False
    assert LiveProcessingManager._is_duplicate_mp4_event(ev4_other_rule, fps) is False
    assert LiveProcessingManager._is_duplicate_mp4_event(ev5_far_space, fps) is False


@pytest.mark.django_db
def test_mp4_live_processing_and_playback_http_apis(client, tmp_path):
    mp4 = _write_test_mp4(tmp_path / "clip.mp4", frame_count=20, fps=10.0)
    scene_data = _sample_scene(source_id=mp4.name, scene_id=f"scene_{mp4.name}")
    scene = SceneConfigRecord.objects.create(
        scene_id=scene_data["scene_id"],
        source_id=mp4.name,
        version=1,
        data_json=scene_data,
    )
    manager = LiveProcessingManager.get_instance()
    try:
        with override_settings(DATA_RAW_DIR=tmp_path):
            # Snapshot preloads YOLO model early
            with patch.object(LiveProcessingManager, "prepare") as prep:
                snap = client.get(f"/api/videos/{mp4.name}/snapshot/?at_ms=0")
                assert snap.status_code == 200
                prep.assert_called_once()

            # Playback API returns 409 when no MP4 session is active
            inactive = client.post(
                "/api/live/playback/",
                data=json.dumps({"action": "pause"}),
                content_type="application/json",
            )
            assert inactive.status_code == 409

            # Start MP4-as-Live session via POST /api/live/processing/
            with patch.object(LiveProcessingManager, "_worker"), patch.object(LiveProcessingManager, "prepare"):
                res = client.post(
                    "/api/live/processing/",
                    data=json.dumps({
                        "source_type": "mp4",
                        "source_id": mp4.name,
                        "scene_config_id": scene.scene_id,
                        "signal": {"mode": "manual", "phase": "A_GREEN"},
                    }),
                    content_type="application/json",
                )
                assert res.status_code == 202
                payload = res.json()
                assert payload["source_type"] == "mp4"
                assert payload["playback"]["filename"] == mp4.name
                assert payload["signal"]["phase"] == "A_GREEN"
                assert manager._signal_thread is None

                changed = client.post(
                    "/api/live/phase/",
                    {"mode": "manual", "phase": "B_GREEN"},
                    content_type="application/json",
                )
                assert changed.status_code == 200
                assert changed.json()["phase"] == "B_GREEN"
                assert manager.timeline.mode == "web_signal_mp4"

                # Preview endpoint serves JPEG from VideoStreamSource
                preview = client.get("/api/live/preview/")
                assert preview.status_code == 200
                assert preview["Content-Type"] == "image/jpeg"

                # Pause -> Seek -> Restart via POST /api/live/playback/
                paused = client.post(
                    "/api/live/playback/",
                    data=json.dumps({"action": "pause"}),
                    content_type="application/json",
                )
                assert paused.status_code == 200
                assert paused.json()["playback"]["paused"] is True

                sought = client.post(
                    "/api/live/playback/",
                    data=json.dumps({"action": "seek", "position_ms": 800}),
                    content_type="application/json",
                )
                assert sought.status_code == 200
                assert sought.json()["playback"]["seek_epoch"] >= 1
                assert sought.json()["playback"]["current_ms"] >= 600

                restarted = client.post(
                    "/api/live/playback/",
                    data=json.dumps({"action": "restart"}),
                    content_type="application/json",
                )
                assert restarted.status_code == 200
                assert restarted.json()["playback"]["paused"] is False
                assert restarted.json()["playback"]["current_ms"] <= 200

                bad_action = client.post(
                    "/api/live/playback/",
                    data=json.dumps({"action": "warp"}),
                    content_type="application/json",
                )
                assert bad_action.status_code == 400

                # DELETE stops MP4 processing and closes VideoStreamSource
                stopped = client.delete("/api/live/processing/")
                assert stopped.status_code == 200
                assert stopped.json()["status"] == "IDLE"
                assert VideoStreamSource.get_instance().is_active() is False
    finally:
        manager.stop()
        VideoStreamSource.get_instance().stop()
