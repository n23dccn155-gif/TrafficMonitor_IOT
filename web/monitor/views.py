"""API and UI Views for TrafficMonitor IoT (Dashboard, Video, Scene, Arduino).
Live camera & violation event views live in live_views.py and are re-exported here.
"""
from __future__ import annotations

import base64
import json
import ntpath
import os
import re
import tempfile
import time
from pathlib import Path

import cv2
import numpy as np

from django.conf import settings
from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET

from src.traffic_monitor.traffic_rules.schemas import SceneConfig

from .live_views import (
    _parse_int,
    _parse_json_object,
    _parse_nonempty_str,
    _require_local_control,
    event_review_api,
    events_list_api,
    live_connect_api,
    live_phase_api,
    live_playback_api,
    live_preview_api,
    live_processing_api,
    live_status_api,
    live_stream_api,
)
from .models import SceneConfigRecord, VideoAsset
from .services.arduino_signal_service import ArduinoSignalService
from .services.live_processing_service import LiveProcessingManager
from .services.live_signal_timer import AUTO_COMMAND_ORDER, DURATION_LIMITS, MANUAL_PHASES
from .services.road_auto_detect_service import detect_tabletop_roads_from_corners
from .services.video_service import (
    extract_snapshot_jpeg,
    list_raw_videos,
    stream_video_with_range,
)
from .services.video_stream_service import VideoStreamSource


SAFE_UPLOAD_NAME_RE = re.compile(r"^[A-Za-z0-9._ -]+$")
MAX_UPLOAD_FILENAME_LEN = 200
MAX_UPLOAD_BYTES = 500 * 1024 * 1024


def _static_version() -> str:
    """Newest mtime of the dashboard JS/CSS, so browsers fetch them again after an update."""
    static_dir = settings.BASE_DIR / "web" / "static"
    files = [*static_dir.glob("js/*.js"), *static_dir.glob("css/*.css")]
    return str(int(max((f.stat().st_mtime for f in files), default=0)))


def _create_next_version(model, version_lookup: dict, create_fields: dict):
    """Create version = latest + 1 under a transaction, retrying races up to 3 times."""
    last_error = None
    for _ in range(3):
        try:
            with transaction.atomic():
                latest = model.objects.filter(**version_lookup).order_by("-version").first()
                version = (latest.version + 1) if latest else 1
                return model.objects.create(version=version, **create_fields)
        except IntegrityError as exc:
            last_error = exc
    raise last_error


def index_view(request):
    """Main surveillance monitoring dashboard."""
    return render(request, "dashboard.html", {"static_version": _static_version()})


@require_GET
def server_time_api(request):
    return JsonResponse(
        {"server_time_ms": time.time_ns() // 1_000_000},
        headers={"Cache-Control": "no-store"},
    )


# --- VIDEO APIS ---


def video_list_api(request):
    videos = list_raw_videos()
    return JsonResponse({"videos": videos})


@csrf_exempt
def video_upload_api(request):
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)
    error = _require_local_control(request)
    if error:
        return error
    file_obj = request.FILES.get("file")
    if not file_obj:
        return JsonResponse({"error": "No file uploaded"}, status=400)
    if not file_obj.name.lower().endswith(".mp4"):
        return JsonResponse({"error": "Only .mp4 files are accepted"}, status=400)

    # Safe destination path with atomic replacement so partial uploads never corrupt raw files.
    clean_filename = ntpath.basename(file_obj.name).strip()
    if (
        not clean_filename
        or len(clean_filename) > MAX_UPLOAD_FILENAME_LEN
        or clean_filename.startswith(".")
        or ".." in clean_filename
        or not SAFE_UPLOAD_NAME_RE.fullmatch(clean_filename)
    ):
        return JsonResponse({"error": "Invalid filename"}, status=400)
    if (getattr(file_obj, "size", 0) or 0) > MAX_UPLOAD_BYTES:
        return JsonResponse({"error": "Video file exceeds maximum size limit (500MB)"}, status=400)

    dest_path = settings.DATA_RAW_DIR / clean_filename
    playback_status = VideoStreamSource.get_instance().get_status()
    if playback_status["connected"] and Path(playback_status["url"]) == Path(clean_filename):
        return JsonResponse({
            "error": "Video trùng tên đang mở. Hãy chọn video có sẵn từ danh sách, "
                     "bấm Đổi Nguồn để đóng phiên đang phát, hoặc đổi tên file rồi tải lại."
        }, status=409)

    tmp_path = None
    try:
        written_bytes = 0
        with tempfile.NamedTemporaryFile(
            dir=settings.DATA_RAW_DIR, prefix=".upload_", suffix=".tmp", delete=False
        ) as destination:
            tmp_path = Path(destination.name)
            for chunk in file_obj.chunks():
                written_bytes += len(chunk)
                if written_bytes > MAX_UPLOAD_BYTES:
                    return JsonResponse({"error": "Video file exceeds maximum size limit (500MB)"}, status=400)
                destination.write(chunk)

        cap = cv2.VideoCapture(str(tmp_path))
        valid_video = False
        try:
            if cap.isOpened():
                ok, frame = cap.read()
                valid_video = bool(ok and frame is not None and getattr(frame, "size", 0) > 0)
        finally:
            cap.release()
        if not valid_video:
            return JsonResponse({"error": "File MP4 không hợp lệ hoặc không đọc được khung hình"}, status=400)

        os.replace(tmp_path, dest_path)
        tmp_path = None
    except PermissionError as exc:
        if getattr(exc, "winerror", None) in {32, 33}:
            return JsonResponse({
                "error": "File MP4 đang được ứng dụng khác sử dụng. Hãy đóng file hoặc đổi tên rồi tải lại."
            }, status=409)
        return JsonResponse({
            "error": "Windows không cho phép lưu hoặc ghi đè file MP4. "
                     "Nếu file đang mở, hãy đóng file hoặc tải lại dưới tên khác."
        }, status=403)
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

    # Reset metadata so the next listing re-reads the overwritten file.
    VideoAsset.objects.update_or_create(
        filename=clean_filename,
        defaults={
            "duration_ms": 0, "fps": 30.0, "width": 0, "height": 0,
            "size_bytes": dest_path.stat().st_size,
        },
    )
    # Warm up YOLO ONNX early while the user proceeds to Step 2.
    LiveProcessingManager.get_instance().prepare()

    return JsonResponse({"status": "success", "filename": clean_filename})


def video_stream_api(request, filename: str):
    try:
        return stream_video_with_range(request, filename)
    except PermissionError as exc:
        return JsonResponse({"error": str(exc)}, status=403)


def video_snapshot_api(request, filename: str):
    at_ms, error = _parse_int(request.GET.get("at_ms"), 0, min_value=0)
    if error:
        return error
    try:
        jpeg_bytes = extract_snapshot_jpeg(filename, at_ms=at_ms)
    except PermissionError as exc:
        return JsonResponse({"error": str(exc)}, status=403)
    if not jpeg_bytes:
        return HttpResponse("Unable to extract snapshot", status=404)
    if filename not in ("live", "droidcam") and not filename.startswith("http"):
        # Preload YOLO ONNX while the user draws road conventions on Frame 0.
        LiveProcessingManager.get_instance().prepare()
    response = HttpResponse(jpeg_bytes, content_type="image/jpeg")
    response["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
    response["Pragma"] = "no-cache"
    response["Expires"] = "0"
    return response


# --- SCENE CONFIG APIS ---


@csrf_exempt
def scene_configs_api(request):
    if request.method == "POST":
        error = _require_local_control(request, require_json=True)
        if error:
            return error
        data, error = _parse_json_object(request)
        if error:
            return error

        source_id, error = _parse_nonempty_str(data, "source_id", default="default", max_length=255)
        if error:
            return error
        scene_id, error = _parse_nonempty_str(data, "scene_id", default=f"scene_{source_id}", max_length=128)
        if error:
            return error
        if "roads" in data and not isinstance(data["roads"], dict):
            return JsonResponse({"error": "Quy ước đường không hợp lệ: roads must be an object"}, status=400)
        try:
            SceneConfig.from_dict(data)
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            return JsonResponse({"error": f"Quy ước đường không hợp lệ: {exc}"}, status=400)

        # Auto-increment version atomically (safe under simultaneous saves).
        rec = _create_next_version(
            SceneConfigRecord,
            {"scene_id": scene_id},
            {"scene_id": scene_id, "source_id": source_id, "data_json": data},
        )
        return JsonResponse(rec.to_dict(), status=201)

    # GET: List configs
    source_id = request.GET.get("source_id")
    qs = SceneConfigRecord.objects.all()
    if source_id:
        qs = qs.filter(source_id=source_id)
    configs = [c.to_dict() for c in qs.order_by("-created_at")]
    if not configs and source_id in (None, "vd3.mp4"):
        fixture_file = settings.BASE_DIR / "web" / "fixtures" / "sample_scene_config.json"
        if fixture_file.is_file():
            try:
                with open(fixture_file, "r", encoding="utf-8") as f:
                    configs = [json.load(f)]
            except Exception:
                pass
    return JsonResponse({"scene_configs": configs})


@csrf_exempt
def scene_auto_detect_api(request):
    """Auto-detect all 8 road conventions from 4 outer tabletop corners (color-agnostic)."""
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)
    error = _require_local_control(request, require_json=True)
    if error:
        return error
    data, error = _parse_json_object(request)
    if error:
        return error

    corners = data.get("corners")
    if not isinstance(corners, list) or len(corners) != 4:
        return JsonResponse({"error": "Cần truyền đúng 4 điểm góc sa bàn."}, status=400)

    image_data_url = data.get("image_data_url")
    frame = None
    if isinstance(image_data_url, str) and image_data_url.strip():
        raw_url = image_data_url.strip()
        if len(raw_url) > 7_000_000:
            return JsonResponse({"error": "Ảnh gửi lên vượt quá giới hạn 5MB."}, status=400)
        if not raw_url.startswith("data:image/") or ";base64," not in raw_url:
            return JsonResponse({"error": "Định dạng image_data_url không hợp lệ."}, status=400)
        try:
            b64_part = raw_url.split(";base64,", 1)[1]
            img_bytes = base64.b64decode(b64_part, validate=True)
            arr = np.frombuffer(img_bytes, dtype=np.uint8)
            frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        except Exception:
            return JsonResponse({"error": "Không giải mã được ảnh snapshot từ trình duyệt."}, status=400)
    else:
        source_id = str(data.get("source_id") or "").strip()
        if not source_id:
            return JsonResponse({"error": "Cần có image_data_url hoặc source_id để lấy khung hình."}, status=400)
        at_ms, err_ms = _parse_int(data.get("at_ms"), 0, min_value=0)
        if err_ms:
            return err_ms
        try:
            jpeg_bytes = extract_snapshot_jpeg(source_id, at_ms=at_ms)
        except PermissionError as exc:
            return JsonResponse({"error": str(exc)}, status=403)
        except Http404 as exc:
            return JsonResponse({"error": str(exc)}, status=404)
        except ValueError as exc:
            return JsonResponse({"error": str(exc)}, status=400)
        arr = np.frombuffer(jpeg_bytes, dtype=np.uint8)
        frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)

    if frame is None or getattr(frame, "size", 0) == 0:
        return JsonResponse({"error": "Không đọc được khung hình ảnh để tự nhận diện đường."}, status=400)

    fh, fw = frame.shape[:2]
    scaled_corners = corners
    ref_size = data.get("reference_size")
    if (
        isinstance(ref_size, list)
        and len(ref_size) == 2
        and isinstance(ref_size[0], (int, float))
        and isinstance(ref_size[1], (int, float))
        and ref_size[0] > 0
        and ref_size[1] > 0
        and (int(round(ref_size[0])) != fw or int(round(ref_size[1])) != fh)
    ):
        sx = fw / float(ref_size[0])
        sy = fh / float(ref_size[1])
        try:
            scaled_corners = [[float(pt[0]) * sx, float(pt[1]) * sy] for pt in corners]
        except (TypeError, ValueError, IndexError):
            return JsonResponse({"error": "Tọa độ 4 góc không hợp lệ."}, status=400)

    try:
        result = detect_tabletop_roads_from_corners(frame, scaled_corners)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    return JsonResponse(result)


# --- ARDUINO SIGNAL API ---


@csrf_exempt
def arduino_signal_api(request):
    """Local USB control. The response always comes from the Uno, not a web timer."""
    error = _require_local_control(request, require_json=request.method == "POST")
    if error:
        return error
    service = ArduinoSignalService.get_instance()
    try:
        if request.method == "GET":
            result = service.status()
            if not result.get("connected"):
                result["ports"] = service.available_ports()
        elif request.method == "POST":
            data, error = _parse_json_object(request)
            if error:
                return error
            action = data.get("action")
            if action in {"auto", "manual"} and LiveProcessingManager.get_instance().is_running():
                # Đang nhận diện live: đèn do timer server điều khiển, gửi lên /api/live/phase/.
                return JsonResponse({"error": "Đèn đang chạy theo timer nhận diện"}, status=409)
            if action == "connect":
                result = service.connect(data.get("port"))
            elif action == "disconnect":
                result = service.disconnect()
            elif action == "auto":
                for bad_key in ("red_a", "red_b", "a_red", "b_red", "redA", "redB"):
                    if bad_key in data:
                        raise ValueError(f"{bad_key} is auto-computed and cannot be configured independently")
                values = []
                for name in AUTO_COMMAND_ORDER:
                    lower, upper = DURATION_LIMITS[name]
                    value = data.get(name)
                    if type(value) is not int or not lower <= value <= upper:
                        raise ValueError(f"{name} must be between {lower} and {upper}")
                    values.append(value)
                apply_mode = data.get("apply_mode", "next_cycle")
                mode_tokens = {"next_cycle": "CYCLE", "immediate": "NOW", "restart": "RESET"}
                if apply_mode not in mode_tokens:
                    raise ValueError("apply_mode must be 'next_cycle', 'immediate', or 'restart'")
                result = service.command(
                    "AUTO " + " ".join(map(str, values)) + " " + mode_tokens[apply_mode]
                )
            elif action == "manual":
                phase = data.get("phase")
                if phase not in MANUAL_PHASES:
                    raise ValueError("Invalid phase")
                result = service.command(f"MANUAL {phase}")
            else:
                raise ValueError("Invalid action")
        else:
            return JsonResponse({"error": "GET or POST required"}, status=405)
        return JsonResponse(result)
    except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except (ConnectionError, OSError, ImportError) as exc:
        return JsonResponse({"error": str(exc), "connected": False}, status=503)


__all__ = [
    "index_view",
    "server_time_api",
    "video_list_api",
    "video_upload_api",
    "video_stream_api",
    "video_snapshot_api",
    "scene_configs_api",
    "scene_auto_detect_api",
    "arduino_signal_api",
    "events_list_api",
    "event_review_api",
    "live_connect_api",
    "live_preview_api",
    "live_stream_api",
    "live_status_api",
    "live_processing_api",
    "live_phase_api",
    "live_playback_api",
]
