"""Backend tests for TrafficMonitor IoT.
Tests HTTP Range, Path Traversal security, Evidence rendering, Event review/dedup,
Upload lock protection, and 100% local-control enforcement on @csrf_exempt endpoints.
"""
import json
from unittest.mock import patch

import numpy as np
import pytest
from django.db import IntegrityError
from django.test import Client, RequestFactory, override_settings

from monitor.models import (
    RuleRunRecord,
    SceneConfigRecord,
    ViolationEventRecord,
)
from monitor.services.droidcam_service import DroidCamManager
from monitor.services.evidence_service import (
    render_violation_evidence_from_frame,
    violation_rule_label,
)
from monitor.services.video_service import get_safe_video_path


@pytest.fixture
def client():
    return Client()


@pytest.mark.django_db
def test_dashboard_renders(client):
    res = client.get("/")
    assert res.status_code == 200
    assert b"TRAFFIC MONITOR IoT" in res.content
    assert b"overlayCanvas" in res.content
    assert b"signal-fsm.js" in res.content
    assert b"mainVideo" not in res.content
    assert b"trackingRunSelect" not in res.content
    assert b"rulesRunButton" not in res.content


@pytest.mark.django_db
def test_scene_config_api_creates_versioned_configs(client):
    res = client.post(
        "/api/scene-configs/",
        data=json.dumps({"source_id": "vd3.mp4", "scene_id": "scene_vd3_test", "roads": {}}),
        content_type="application/json",
    )
    assert res.status_code == 201
    assert res.json()["version"] == 1

    res2 = client.post(
        "/api/scene-configs/",
        data=json.dumps({"source_id": "vd3.mp4", "scene_id": "scene_vd3_test", "roads": {}}),
        content_type="application/json",
    )
    assert res2.status_code == 201
    assert res2.json()["version"] == 2


@pytest.mark.django_db
def test_video_http_range_streaming(client, tmp_path):
    """Test HTTP 206 Partial Content Range streaming for video seeking."""
    (tmp_path / "sample.mp4").write_bytes(bytes(range(256)) * 8)
    with override_settings(DATA_RAW_DIR=tmp_path):
        res = client.get("/api/videos/sample.mp4/stream/", HTTP_RANGE="bytes=0-1023")
    assert res.status_code == 206
    assert "Content-Range" in res.headers
    assert res.headers["Content-Range"].startswith("bytes 0-1023/")
    assert res.headers["Accept-Ranges"] == "bytes"
    assert len(b"".join(res.streaming_content)) == 1024


@pytest.mark.django_db
def test_path_traversal_prevention(client):
    """Attempting path traversal must be rejected."""
    with pytest.raises((PermissionError, Exception)):
        get_safe_video_path("../../windows/system32/cmd.exe")

    res = client.get("/api/videos/..%2F..%2Fwindows/stream/")
    assert res.status_code in (400, 403, 404)


@pytest.mark.django_db
def test_video_snapshot_rejects_bad_integer(client):
    assert client.get("/api/videos/vd3.mp4/snapshot/?at_ms=abc").status_code == 400


@pytest.mark.django_db
def test_video_stream_permission_error_returns_403():
    request = RequestFactory().get("/api/videos/../secret.mp4/stream/")
    from monitor.views import video_stream_api

    response = video_stream_api(request, "../secret.mp4")
    assert response.status_code == 403


@pytest.mark.django_db
def test_video_http_range_rejects_out_of_bounds_and_reversed(client, tmp_path):
    payload = b"x" * 100
    (tmp_path / "short.mp4").write_bytes(payload)
    (tmp_path / "empty.mp4").write_bytes(b"")
    with override_settings(DATA_RAW_DIR=tmp_path):
        past_eof = client.get("/api/videos/short.mp4/stream/", HTTP_RANGE="bytes=200-300")
        reversed_range = client.get("/api/videos/short.mp4/stream/", HTTP_RANGE="bytes=60-10")
        empty_file = client.get("/api/videos/empty.mp4/stream/", HTTP_RANGE="bytes=0-")
    for response in (past_eof, reversed_range, empty_file):
        assert response.status_code == 416
        assert response["Accept-Ranges"] == "bytes"
    assert past_eof["Content-Range"] == "bytes */100"
    assert reversed_range["Content-Range"] == "bytes */100"
    assert empty_file["Content-Range"] == "bytes */0"


@pytest.mark.django_db
def test_event_review_rejects_invalid_status(client):
    ViolationEventRecord.objects.create(
        event_id="review_event", rule_type="red_light", track_id=1,
        event_timestamp_ms=0, bbox_xyxy=[0, 0, 1, 1],
    )
    bad = client.patch(
        "/api/events/review_event/review/",
        data=json.dumps({"review_status": "maybe"}),
        content_type="application/json",
    )
    assert bad.status_code == 400
    assert bad.json()["error"] == "Invalid review_status"
    ok = client.patch(
        "/api/events/review_event/review/",
        data=json.dumps({"review_status": "confirmed"}),
        content_type="application/json",
    )
    assert ok.status_code == 200
    assert ok.json()["review_status"] == "confirmed"


def test_render_violation_evidence_scales_reference_bbox(tmp_path):
    """Rule-space bbox is scaled onto the source frame and Vietnamese label renders."""
    frame = np.zeros((480, 640, 3), dtype=np.uint8)
    drawn = []

    def capture_rectangle(img, pt1, pt2, *args, **kwargs):
        drawn.append((tuple(pt1), tuple(pt2)))

    with override_settings(MEDIA_ROOT=tmp_path), \
            patch("monitor.services.evidence_service.cv2.rectangle", side_effect=capture_rectangle):
        full_url, crop_url = render_violation_evidence_from_frame(
            frame=frame,
            event_id="scale_event",
            timestamp_ms=1000,
            track_id=7,
            bbox_xyxy=[320, 240, 640, 480],
            rule_type="red_light",
            reference_size=[1280, 960],
        )
    assert full_url == "/media/evidence/scale_event_full.jpg"
    assert crop_url == "/media/evidence/scale_event_crop.jpg"
    assert drawn[0] == ((160, 120), (320, 240))
    assert (tmp_path / "evidence" / "scale_event_full.jpg").is_file()
    assert (tmp_path / "evidence" / "scale_event_crop.jpg").is_file()


def test_violation_rule_label_translations():
    """Verify backend violation rule label translations match frontend labels."""
    assert violation_rule_label("red_light") == "Vượt Đèn Đỏ"
    assert violation_rule_label("wrong_way") == "Ngược Chiều"
    assert violation_rule_label("lane_encroachment") == "Lấn Vạch"
    assert violation_rule_label("unknown_rule") == "Vượt Đèn Đỏ"


@pytest.mark.django_db
def test_duplicate_event_prevention_constraint():
    """Verify database unique constraint strictly rejects duplicate event_id."""
    ViolationEventRecord.objects.create(
        event_id="unique_run_01_trk5_red_light",
        rule_type="red_light",
        track_id=5,
        event_timestamp_ms=5000,
        bbox_xyxy=[100, 100, 200, 200],
    )

    from django.db import transaction

    with pytest.raises(IntegrityError):
        with transaction.atomic():
            ViolationEventRecord.objects.create(
                event_id="unique_run_01_trk5_red_light",
                rule_type="red_light",
                track_id=5,
                event_timestamp_ms=5033,
                bbox_xyxy=[105, 100, 205, 200],
            )

    assert ViolationEventRecord.objects.filter(event_id="unique_run_01_trk5_red_light").count() == 1


@pytest.mark.django_db
def test_droidcam_mock_connection():
    """Test DroidCam manager mock stream connect, frame buffer, and status."""
    mgr = DroidCamManager.get_instance()
    res = mgr.connect("mock://droidcam")
    assert res["status"] == "connected"

    status = mgr.get_status()
    assert status["connected"] is True
    assert status["is_mock"] is True

    import time
    time.sleep(0.1)
    jpeg = mgr.get_latest_jpeg()
    assert jpeg is not None
    assert len(jpeg) > 100
    mgr.stop()


@pytest.mark.django_db
def test_empty_camera_url_does_not_start_mock(client):
    response = client.post(
        "/api/live/connect/",
        data=json.dumps({"url": ""}),
        content_type="application/json",
    )
    assert response.status_code == 400
    assert DroidCamManager.get_instance().get_status()["connected"] is False


@pytest.mark.django_db
def test_droidcam_reconnect_and_snapshot(client):
    """Test connecting, fetching snapshot, stopping, reconnecting, and verifying fresh frame."""
    mgr = DroidCamManager.get_instance()
    mgr.connect("mock://droidcam")
    import time
    time.sleep(0.1)

    res = client.get("/api/videos/live/snapshot/")
    assert res.status_code == 200
    assert res.headers["Cache-Control"].startswith("no-cache")
    assert len(res.content) > 100

    mgr.connect("mock://droidcam")
    time.sleep(0.1)
    res2 = client.get("/api/videos/live/snapshot/")
    assert res2.status_code == 200
    assert len(res2.content) > 100
    mgr.stop()


def test_evidence_pillow_label_is_red_and_crop_omits_banner(tmp_path):
    """Pillow badge must be red (not BGR-swapped blue) and _crop.jpg must stay clean."""
    import cv2

    frame = np.full((300, 400, 3), 255, dtype=np.uint8)
    with override_settings(MEDIA_ROOT=tmp_path):
        full_url, crop_url = render_violation_evidence_from_frame(
            frame=frame,
            event_id="red_badge_ev",
            timestamp_ms=1500,
            track_id=9,
            bbox_xyxy=[100, 100, 180, 180],
            rule_type="red_light",
        )
        render_violation_evidence_from_frame(
            frame=frame,
            event_id="top_edge_ev",
            timestamp_ms=2000,
            track_id=10,
            bbox_xyxy=[50, 0, 120, 60],
            rule_type="wrong_way",
        )
    assert full_url == "/media/evidence/red_badge_ev_full.jpg"
    assert crop_url == "/media/evidence/red_badge_ev_crop.jpg"
    full_img = cv2.imread(str(tmp_path / "evidence" / "red_badge_ev_full.jpg"))
    crop_img = cv2.imread(str(tmp_path / "evidence" / "red_badge_ev_crop.jpg"))
    assert full_img is not None and crop_img is not None
    badge_region = full_img[80:100, 100:180]
    has_red_bg = np.any((badge_region[:, :, 2] > 180) & (badge_region[:, :, 0] < 60))
    has_blue_bg = np.any((badge_region[:, :, 0] > 180) & (badge_region[:, :, 2] < 60))
    assert has_red_bg and not has_blue_bg
    assert int(crop_img[2, 2, 0]) > 200 and int(crop_img[2, 2, 1]) > 200 and int(crop_img[2, 2, 2]) > 200
    top_img = cv2.imread(str(tmp_path / "evidence" / "top_edge_ev_full.jpg"))
    assert top_img is not None


@pytest.mark.django_db
def test_views_reject_boolean_ints_and_null_config_strings(client):
    bad_limit = client.get("/api/events/?limit=True")
    assert bad_limit.status_code == 400

    for payload in (
        {"source_id": None, "scene_id": "s1"},
        {"source_id": "vd3.mp4", "scene_id": ""},
    ):
        res = client.post("/api/scene-configs/", data=json.dumps(payload), content_type="application/json")
        assert res.status_code == 400


def test_sqlite_connection_hook_enables_wal_and_busy_timeout(tmp_path):
    import sqlite3
    from contextlib import closing
    from types import SimpleNamespace
    from monitor.apps import _configure_sqlite

    db_file = tmp_path / "wal_check.sqlite3"
    conn = sqlite3.connect(str(db_file))
    try:
        fake_django_conn = SimpleNamespace(vendor="sqlite", cursor=lambda: closing(conn.cursor()))
        _configure_sqlite(None, fake_django_conn)
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        timeout = conn.execute("PRAGMA busy_timeout;").fetchone()[0]
        assert str(mode).lower() == "wal"
        assert int(timeout) == 20000
    finally:
        conn.close()


@pytest.mark.django_db
def test_evidence_unicode_path_and_ascii_fallback_at_top_edge(tmp_path):
    import cv2

    unicode_dir = tmp_path / "thư_mục_tiếng_việt"
    frame = np.zeros((240, 320, 3), dtype=np.uint8)
    with override_settings(MEDIA_ROOT=unicode_dir):
        full_url, crop_url = render_violation_evidence_from_frame(
            frame=frame, event_id="ev_unicode_01", timestamp_ms=1500,
            track_id=7, bbox_xyxy=[20, 0, 80, 60], rule_type="red_light",
        )
        assert full_url == "/media/evidence/ev_unicode_01_full.jpg"
        assert crop_url == "/media/evidence/ev_unicode_01_crop.jpg"
        assert (unicode_dir / "evidence" / "ev_unicode_01_full.jpg").is_file()
        assert (unicode_dir / "evidence" / "ev_unicode_01_crop.jpg").is_file()

        with patch("monitor.services.evidence_service._load_font", return_value=None):
            full_fallback, crop_fallback = render_violation_evidence_from_frame(
                frame=frame, event_id="ev_nofont_top", timestamp_ms=1500,
                track_id=8, bbox_xyxy=[20, 0, 80, 60], rule_type="wrong_way",
            )
            assert full_fallback.endswith("_full.jpg") and crop_fallback.endswith("_crop.jpg")
            img_bytes = (unicode_dir / "evidence" / "ev_nofont_top_full.jpg").read_bytes()
            decoded = cv2.imdecode(np.frombuffer(img_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
            assert decoded is not None
            top_band = decoded[0:20, 20:140]
            assert np.any((top_band[:, :, 2] > 180) & (top_band[:, :, 0] < 60))


@pytest.mark.django_db
def test_views_validation_events_and_upload_safety(client, tmp_path):
    import cv2
    from django.core.files.uploadedfile import SimpleUploadedFile

    # 1. scene_configs_api rejects malformed structures with 400.
    bad_scene = client.post(
        "/api/scene-configs/",
        data=json.dumps({"source_id": "vd3.mp4", "scene_id": "bad_s", "roads": "not_a_dict"}),
        content_type="application/json",
    )
    assert bad_scene.status_code == 400

    # 2. events_list_api returns total matching count when ?limit is supplied,
    # and event_review_api stores "" rather than "None" when review_note is null.
    scene = SceneConfigRecord.objects.create(scene_id="scene_alpha", version=1, source_id="v.mp4", data_json={"roads": {}})
    rr = RuleRunRecord.objects.create(rule_run_id="live_test_run_01", scene_config=scene)
    for idx in range(3):
        ViolationEventRecord.objects.create(
            event_id=f"ev_tot_{idx}", rule_run=rr, rule_type="red_light",
            track_id=idx, event_timestamp_ms=1000 * idx,
        )
    limited = client.get(f"/api/events/?run_id={rr.rule_run_id}&limit=1")
    assert limited.status_code == 200
    assert len(limited.json()["events"]) == 1
    assert limited.json()["total"] == 3

    reviewed = client.patch(
        "/api/events/ev_tot_0/review/",
        data=json.dumps({"review_status": "confirmed", "review_note": None}),
        content_type="application/json",
    )
    assert reviewed.status_code == 200
    assert reviewed.json()["review_note"] == ""

    # 3. video_upload_api rejects corrupt MP4 without overwriting existing good file,
    # rejects filenames > 200 chars, handles active-playback/Windows locks with 409,
    # and accepts a valid OpenCV-readable MP4.
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    with override_settings(DATA_RAW_DIR=raw_dir):
        valid_sample = tmp_path / "valid_upload.mp4"
        writer = cv2.VideoWriter(str(valid_sample), cv2.VideoWriter_fourcc(*"mp4v"), 10.0, (64, 64))
        for _ in range(3):
            writer.write(np.zeros((64, 64, 3), dtype=np.uint8))
        writer.release()
        valid_bytes = valid_sample.read_bytes()

        ok_upload = client.post(
            "/api/videos/upload/",
            {"file": SimpleUploadedFile("good.mp4", valid_bytes, content_type="video/mp4")},
        )
        assert ok_upload.status_code == 200
        assert (raw_dir / "good.mp4").read_bytes() == valid_bytes

        from monitor.services.video_stream_service import VideoStreamSource

        source = VideoStreamSource.get_instance()
        try:
            source.open("good.mp4", start_paused=True)
            locked_upload = client.post(
                "/api/videos/upload/",
                {"file": SimpleUploadedFile("good.mp4", valid_bytes, content_type="video/mp4")},
            )
            assert locked_upload.status_code == 409
            assert "đang mở" in locked_upload.json()["error"]
            assert source.get_status()["connected"]
        finally:
            source.stop()

        sharing_error = PermissionError("File is in use")
        sharing_error.winerror = 32
        with patch("monitor.views.os.replace", side_effect=sharing_error):
            locked_by_other_app = client.post(
                "/api/videos/upload/",
                {"file": SimpleUploadedFile("good.mp4", valid_bytes, content_type="video/mp4")},
            )
        assert locked_by_other_app.status_code == 409
        assert locked_by_other_app.json()["error"]
        assert not list(raw_dir.glob(".upload_*.tmp"))
        assert (raw_dir / "good.mp4").read_bytes() == valid_bytes

        retried_upload = client.post(
            "/api/videos/upload/",
            {"file": SimpleUploadedFile("good.mp4", valid_bytes, content_type="video/mp4")},
        )
        assert retried_upload.status_code == 200

        corrupt_upload = client.post(
            "/api/videos/upload/",
            {"file": SimpleUploadedFile("good.mp4", b"NOT_A_VIDEO", content_type="video/mp4")},
        )
        assert corrupt_upload.status_code == 400
        assert (raw_dir / "good.mp4").read_bytes() == valid_bytes

        too_long = client.post(
            "/api/videos/upload/",
            {"file": SimpleUploadedFile("a" * 205 + ".mp4", valid_bytes, content_type="video/mp4")},
        )
        assert too_long.status_code == 400


@pytest.mark.django_db
def test_all_csrf_exempt_endpoints_enforce_local_control(client):
    """Every @csrf_exempt endpoint registered in monitor.urls must block non-local and cross-origin writes."""
    from monitor.urls import urlpatterns

    csrf_exempt_routes = [
        p.name for p in urlpatterns if getattr(p.callback, "csrf_exempt", False)
    ]
    expected_routes = {
        "video_upload": "/api/videos/upload/",
        "scene_configs": "/api/scene-configs/",
        "scene_auto_detect": "/api/scene-configs/auto-detect/",
        "arduino_signal": "/api/arduino/signal/",
        "event_review": "/api/events/ev_any/review/",
        "live_connect": "/api/live/connect/",
        "live_processing": "/api/live/processing/",
        "live_phase": "/api/live/phase/",
        "live_playback": "/api/live/playback/",
    }
    assert set(csrf_exempt_routes) == set(expected_routes.keys())

    for name, url in expected_routes.items():
        remote_res = client.post(
            url,
            data=json.dumps({}),
            content_type="application/json",
            REMOTE_ADDR="192.168.1.99",
        )
        assert remote_res.status_code == 403, f"{name} allowed non-local REMOTE_ADDR"

        cross_origin_res = client.post(
            url,
            data=json.dumps({}),
            content_type="application/json",
            HTTP_ORIGIN="https://evil.example",
        )
        assert cross_origin_res.status_code == 403, f"{name} allowed cross-origin POST"
