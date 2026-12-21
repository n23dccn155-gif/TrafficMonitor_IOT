"""API and UI Views for TrafficMonitor IoT.
Implements the contract defined in docs/WEB_API_CONTRACT.md.
"""
from __future__ import annotations

import base64
import hashlib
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
from django.http import Http404, HttpResponse, JsonResponse, StreamingHttpResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET

from src.traffic_monitor.traffic_rules.engine import RuleEngine
from src.traffic_monitor.traffic_rules.schemas import SceneConfig, SignalTimeline

from .models import (
    RuleRunRecord,
    SceneConfigRecord,
    SignalTimelineRecord,
    TrackingJob,
    VideoAsset,
    ViolationEventRecord,
)
from .services.droidcam_service import DroidCamManager
from .services.arduino_signal_service import ArduinoSignalService
from .services.live_signal_timer import AUTO_COMMAND_ORDER, DURATION_LIMITS, MANUAL_PHASES
from .services.evidence_service import create_violation_evidence
from .services.job_service import JobManager
from .services.live_processing_service import LiveProcessingManager
from .services.road_auto_detect_service import detect_tabletop_roads_from_corners
from .services.track_service import find_run_output_dir, get_windowed_tracks, list_tracking_runs
from .services.video_service import (
    extract_snapshot_jpeg,
    get_safe_video_path,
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


def _require_local_control(request, require_json: bool = False):
    """Shared guard for endpoints that touch the camera or the Arduino USB port."""
    if request.META.get("REMOTE_ADDR") not in {"127.0.0.1", "::1"}:
        return JsonResponse({"error": "Control is local only"}, status=403)
    origin = request.META.get("HTTP_ORIGIN")
    if origin and origin.rstrip("/") != f"{request.scheme}://{request.get_host()}":
        return JsonResponse({"error": "Cross-origin control is forbidden"}, status=403)
    content_type = (request.content_type or "").split(";")[0].strip().lower()
    if require_json and content_type != "application/json":
        return JsonResponse({"error": "JSON required"}, status=415)
    return None


def _parse_json_object(request):
    """Return (dict, None) or (None, 400 response) for a JSON object body."""
    try:
        data = json.loads(request.body or b"null")
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
        return None, JsonResponse({"error": "Invalid JSON"}, status=400)
    if not isinstance(data, dict):
        return None, JsonResponse({"error": "JSON object required"}, status=400)
    return data, None


def _parse_int(value, default, *, min_value=None, max_value=None):
    """Return (int, None) or (None, 400 response) for query/body numbers."""
    if value is None or value == "":
        return default, None
    if isinstance(value, bool):
        return None, JsonResponse({"error": f"Invalid integer: {value}"}, status=400)
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None, JsonResponse({"error": f"Invalid integer: {value}"}, status=400)
    if min_value is not None and parsed < min_value:
        return None, JsonResponse({"error": f"Value must be >= {min_value}"}, status=400)
    if max_value is not None and parsed > max_value:
        return None, JsonResponse({"error": f"Value must be <= {max_value}"}, status=400)
    return parsed, None


def _parse_nonempty_str(data: dict, key: str, default: str | None = None, *, max_length: int = 128):
    """Return (str, None) or (None, 400 response) rejecting null/blank/non-string values."""
    if key not in data:
        if default is None:
            return None, JsonResponse({"error": f"{key} is required"}, status=400)
        return default, None
    val = data[key]
    if not isinstance(val, str):
        return None, JsonResponse({"error": f"{key} must be a string"}, status=400)
    cleaned = val.strip()
    if not cleaned:
        return None, JsonResponse({"error": f"{key} must not be empty"}, status=400)
    if len(cleaned) > max_length:
        return None, JsonResponse({"error": f"{key} exceeds {max_length} characters"}, status=400)
    return cleaned, None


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


# --- TRACKING JOBS APIS ---

@csrf_exempt
def tracking_jobs_api(request):
    if request.method == "POST":
        data, error = _parse_json_object(request)
        if error:
            return error

        source, error = _parse_nonempty_str(data, "source", default="vd3.mp4", max_length=255)
        if error:
            return error
        algo = str(data.get("algorithm", "3"))
        if algo not in {"1", "2", "3"}:
            return JsonResponse({"error": "algorithm must be '1', '2', or '3'"}, status=400)
        width, error = _parse_int(data.get("width"), 1280, min_value=160, max_value=3840)
        if error:
            return error
        tile_imgsz, error = _parse_int(data.get("tile_imgsz"), 640, min_value=160, max_value=1920)
        if error:
            return error

        try:
            job = JobManager.start_job(source_name=source, algorithm=algo, width=width, tile_imgsz=tile_imgsz)
            return JsonResponse(job.to_dict(), status=201)
        except Exception as e:
            return JsonResponse({"error": str(e)}, status=400)

    # GET: Reconcile any orphaned jobs from a previous server restart before listing.
    JobManager.reconcile_stale_jobs()
    jobs = [j.to_dict() for j in TrackingJob.objects.order_by("-created_at")[:20]]
    return JsonResponse({"jobs": jobs})


def tracking_job_detail_api(request, job_id: str):
    try:
        job = TrackingJob.objects.get(job_id=job_id)
        return JsonResponse(job.to_dict())
    except TrackingJob.DoesNotExist:
        return JsonResponse({"error": "Job not found"}, status=404)


def track_window_api(request, run_id: str):
    from_ms, error = _parse_int(request.GET.get("from_ms"), 0, min_value=0)
    if error:
        return error
    to_ms, error = _parse_int(request.GET.get("to_ms"), 5000, min_value=0)
    if error:
        return error
    result = get_windowed_tracks(run_id, from_ms=from_ms, to_ms=to_ms)
    return JsonResponse(result)


def tracking_runs_api(request):
    return JsonResponse({"runs": list_tracking_runs(request.GET.get("source", ""))})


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


# --- SIGNAL TIMELINE APIS ---

@csrf_exempt
def signal_timelines_api(request):
    if request.method == "POST":
        data, error = _parse_json_object(request)
        if error:
            return error

        video_id, error = _parse_nonempty_str(data, "video_id", default="default", max_length=255)
        if error:
            return error
        timeline_id, error = _parse_nonempty_str(data, "timeline_id", default=f"timeline_{video_id}", max_length=128)
        if error:
            return error
        mode, error = _parse_nonempty_str(data, "mode", default="simulation", max_length=32)
        if error:
            return error
        if "changes" in data and not isinstance(data["changes"], list):
            return JsonResponse({"error": "Lịch sử pha đèn không hợp lệ: changes must be a list"}, status=400)
        try:
            SignalTimeline.from_dict(data)
        except (KeyError, ValueError, TypeError, AttributeError) as exc:
            return JsonResponse({"error": f"Lịch sử pha đèn không hợp lệ: {exc}"}, status=400)

        rec = _create_next_version(
            SignalTimelineRecord,
            {"timeline_id": timeline_id},
            {
                "timeline_id": timeline_id,
                "video_id": video_id,
                "mode": mode,
                "data_json": data,
            },
        )
        return JsonResponse(rec.to_dict(), status=201)

    video_id = request.GET.get("video_id")
    qs = SignalTimelineRecord.objects.all()
    if video_id:
        qs = qs.filter(video_id=video_id)
    timelines = [t.to_dict() for t in qs.order_by("-created_at")]
    return JsonResponse({"timelines": timelines})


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


# --- RULE ENGINE & VIOLATION EVENTS APIS ---

@csrf_exempt
def rules_run_api(request):
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)

    data, error = _parse_json_object(request)
    if error:
        return error

    tracking_run_id, error = _parse_nonempty_str(data, "tracking_run_id", max_length=128)
    if error:
        return error
    source_id, error = _parse_nonempty_str(data, "source_id", max_length=255)
    if error:
        return error
    scene_config_id = data.get("scene_config_id")
    if scene_config_id is not None and not isinstance(scene_config_id, str):
        return JsonResponse({"error": "scene_config_id must be a string"}, status=400)
    signal_timeline_id = data.get("signal_timeline_id")
    if signal_timeline_id is not None and not isinstance(signal_timeline_id, str):
        return JsonResponse({"error": "signal_timeline_id must be a string"}, status=400)

    run_dir = find_run_output_dir(tracking_run_id)
    if not run_dir:
        return JsonResponse({"error": f"tracks.jsonl not found for run {tracking_run_id}"}, status=404)
    tracks_file = run_dir / "tracks.jsonl"
    if not tracks_file.is_file():
        return JsonResponse({"error": f"tracks.jsonl not found for run {tracking_run_id}"}, status=404)
    summary_file = run_dir / "summary.json"
    if not summary_file.is_file():
        return JsonResponse({"error": "Thiếu thông tin nguồn của bản tracking"}, status=400)
    try:
        summary = json.loads(summary_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return JsonResponse({"error": "Không đọc được thông tin bản tracking"}, status=400)
    if ntpath.basename(str(summary.get("source", ""))) != source_id:
        return JsonResponse({"error": "Bản tracking không thuộc video đã chọn"}, status=400)

    scene_record = SceneConfigRecord.objects.filter(
        scene_id=scene_config_id, source_id=source_id
    ).order_by("-version").first()

    if not scene_record:
        return JsonResponse({
            "error": "Chưa có quy ước ngã tư! Vui lòng vẽ các vạch dừng/tim đường rồi bấm 'Lưu Quy Ước' trước khi chấm vi phạm."
        }, status=400)

    scene = None
    try:
        scene = SceneConfig.from_dict(scene_record.to_dict())
    except (KeyError, ValueError, TypeError) as exc:
        return JsonResponse({"error": f"Quy ước đường không hợp lệ: {exc}"}, status=400)

    # Recorded video has no signal evidence unless a synchronized timeline is supplied.
    timeline = None
    timeline_record = None
    if signal_timeline_id:
        timeline_record = SignalTimelineRecord.objects.filter(
            timeline_id=signal_timeline_id, video_id=scene_record.source_id
        ).order_by("-version").first()
        if not timeline_record:
            return JsonResponse({"error": "Chưa có lịch sử pha đèn cho video đã chọn"}, status=400)
        try:
            timeline = SignalTimeline.from_dict(timeline_record.to_dict())
        except (KeyError, ValueError, TypeError) as exc:
            return JsonResponse({"error": f"Lịch sử pha đèn không hợp lệ: {exc}"}, status=400)

    # Create RuleRunRecord (include DB PKs so distinct scene_ids at the same version never collide).
    base_rule_run_id = (
        f"rulerun_{tracking_run_id}_sc{scene_record.pk}_v{scene_record.version}"
        f"_t{timeline_record.pk if timeline_record else 0}"
    )
    if len(base_rule_run_id) > 80:
        digest = hashlib.sha1(base_rule_run_id.encode("utf-8")).hexdigest()[:16]
        rule_run_id = f"rulerun_{digest}_sc{scene_record.pk}_v{scene_record.version}"
    else:
        rule_run_id = base_rule_run_id
    rule_run_rec, _ = RuleRunRecord.objects.get_or_create(
        rule_run_id=rule_run_id,
        defaults={
            "tracking_job": TrackingJob.objects.filter(job_id=tracking_run_id).first(),
            "scene_config": scene_record,
            "signal_timeline": timeline_record,
        },
    )

    # Execute RuleEngine
    engine = RuleEngine(scene=scene, timeline=timeline, rule_run_id=rule_run_id)
    generated_events = engine.process_tracks_file(tracks_file)
    detected_at = timezone.now()

    # Determine source video for evidence capture (rejects path traversal).
    try:
        source_video_path = get_safe_video_path(source_id)
    except PermissionError as exc:
        return JsonResponse({"error": str(exc)}, status=403)
    except Http404 as exc:
        return JsonResponse({"error": str(exc)}, status=404)

    saved_events = []
    for ev in generated_events:
        existing = ViolationEventRecord.objects.filter(event_id=ev.event_id).first()
        if existing:
            # Re-running the same rules must not decode the video or overwrite images.
            saved_events.append(existing.to_dict())
            continue

        # Create evidence images
        full_url, crop_url = create_violation_evidence(
            video_path=source_video_path,
            event_id=ev.event_id,
            timestamp_ms=ev.event_timestamp_ms,
            track_id=ev.track_id,
            bbox_xyxy=ev.bbox_xyxy,
            rule_type=ev.rule_type,
            reference_size=scene.reference_size,
        )

        rec, created = ViolationEventRecord.objects.get_or_create(
            event_id=ev.event_id,
            defaults={
                "rule_run": rule_run_rec,
                "segment_id": ev.segment_id,
                "rule_type": ev.rule_type,
                "track_id": ev.track_id,
                "vehicle_type": ev.vehicle_type,
                "event_timestamp_ms": ev.event_timestamp_ms,
                "detected_at": detected_at,
                "bbox_xyxy": ev.bbox_xyxy,
                "scene_config_version": ev.scene_config_version,
                "signal_source": ev.signal_source,
                "reason": ev.reason,
                "full_image_path": full_url,
                "crop_image_path": crop_url,
            },
        )
        saved_events.append(rec.to_dict())

    return JsonResponse(
        {
            "rule_run_id": rule_run_id,
            "events_count": len(saved_events),
            "events": saved_events,
        }
    )


def events_list_api(request):
    limit, error = _parse_int(request.GET.get("limit"), None, min_value=1, max_value=1000)
    if error:
        return error
    qs = ViolationEventRecord.objects.all()
    run_id = request.GET.get("run_id")
    if run_id:
        qs = qs.filter(rule_run_id=run_id)
    rule_type = request.GET.get("rule_type")
    review_status = request.GET.get("review_status")
    if rule_type:
        qs = qs.filter(rule_type=rule_type)
    if review_status:
        qs = qs.filter(review_status=review_status)

    qs = qs.order_by("-event_timestamp_ms")
    total = qs.count()
    if limit is not None:
        qs = qs[:limit]
    events = [e.to_dict() for e in qs]
    return JsonResponse({"events": events, "total": total})


@csrf_exempt
def event_review_api(request, event_id: str):
    if request.method not in ("PATCH", "POST"):
        return JsonResponse({"error": "PATCH or POST required"}, status=405)
    error = _require_local_control(request, require_json=True)
    if error:
        return error

    try:
        rec = ViolationEventRecord.objects.get(event_id=event_id)
    except ViolationEventRecord.DoesNotExist:
        return JsonResponse({"error": "Event not found"}, status=404)

    data, error = _parse_json_object(request)
    if error:
        return error

    if "review_status" in data and data["review_status"] not in ("pending", "confirmed", "dismissed"):
        return JsonResponse({"error": "Invalid review_status"}, status=400)
    if "review_status" in data:
        rec.review_status = data["review_status"]
    if "review_note" in data:
        rec.review_note = "" if data["review_note"] is None else str(data["review_note"])

    rec.save()
    return JsonResponse(rec.to_dict())


# --- DROIDCAM LIVE APIS ---

@csrf_exempt
def live_connect_api(request):
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)
    error = _require_local_control(request, require_json=True)
    if error:
        return error
    data, error = _parse_json_object(request)
    if error:
        return error

    url = data.get("url", "mock://droidcam")
    if not isinstance(url, str) or not url.strip():
        return JsonResponse({"error": "Bạn chưa nhập địa chỉ camera"}, status=400)
    LiveProcessingManager.get_instance().stop()
    mgr = DroidCamManager.get_instance()
    try:
        res = mgr.connect(url)
    except ValueError as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    LiveProcessingManager.get_instance().prepare()
    return JsonResponse(res)


def live_preview_api(request):
    mgr = LiveProcessingManager.get_instance().get_active_frame_source()
    jpeg_bytes = mgr.get_latest_jpeg(wait_timeout=0.1, max_age_ms=2000)
    if not jpeg_bytes:
        return HttpResponse("No live frame available", status=503)
    response = HttpResponse(jpeg_bytes, content_type="image/jpeg")
    response["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
    response["Pragma"] = "no-cache"
    response["Expires"] = "0"
    return response


def live_stream_api(request):
    """Stream active live camera or MP4-as-Live frames as multipart MJPEG (~20 FPS)."""

    def _frames():
        last_key = None
        idle_ticks = 0
        while True:
            mgr = LiveProcessingManager.get_instance().get_active_frame_source()
            jpeg_bytes, ts = mgr.get_latest_jpeg_with_ts(wait_timeout=0.05, max_age_ms=2500)
            if jpeg_bytes is None:
                idle_ticks += 1
                if idle_ticks > 100:  # ~5s with no fresh frames
                    break
                time.sleep(0.05)
                continue
            idle_ticks = 0
            key = (id(mgr), ts)
            if key != last_key:
                last_key = key
                header = (
                    b"--frame\r\n"
                    b"Content-Type: image/jpeg\r\n"
                    + f"Content-Length: {len(jpeg_bytes)}\r\n\r\n".encode("ascii")
                )
                yield header + jpeg_bytes + b"\r\n"
            time.sleep(0.045)

    response = StreamingHttpResponse(
        _frames(), content_type="multipart/x-mixed-replace; boundary=frame"
    )
    response["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
    response["Pragma"] = "no-cache"
    return response


def live_status_api(request):
    mgr = LiveProcessingManager.get_instance().get_active_frame_source()
    return JsonResponse(mgr.get_status())


@csrf_exempt
def live_processing_api(request):
    manager = LiveProcessingManager.get_instance()
    if request.method == "GET":
        return JsonResponse(manager.get_status())
    error = _require_local_control(request, require_json=request.method == "POST")
    if error:
        return error
    if request.method == "DELETE":
        manager.stop()
        return JsonResponse(manager.get_status())
    if request.method != "POST":
        return JsonResponse({"error": "GET, POST or DELETE required"}, status=405)
    data, error = _parse_json_object(request)
    if error:
        return error
    try:
        source_type = data.get("source_type", "live")
        if source_type not in ("live", "mp4"):
            return JsonResponse({"error": "source_type must be 'live' or 'mp4'"}, status=400)
        scene_id = data.get("scene_config_id")
        if scene_id is not None and not isinstance(scene_id, str):
            return JsonResponse({"error": "scene_config_id must be a string"}, status=400)

        if source_type == "mp4":
            source_id, err = _parse_nonempty_str(data, "source_id", max_length=255)
            if err:
                return err
            scene = SceneConfigRecord.objects.filter(
                scene_id=scene_id, source_id=source_id
            ).order_by("-version").first()
            if not scene:
                return JsonResponse({"error": "Không tìm thấy quy ước đường đã lưu cho video này"}, status=404)
            return JsonResponse(
                manager.start(scene, signal_config=None, source_mode="mp4", video_filename=source_id),
                status=202,
            )

        scene = SceneConfigRecord.objects.filter(scene_id=scene_id, source_id="live").order_by("-version").first()
        if not scene:
            return JsonResponse({"error": "Không tìm thấy quy ước camera đã lưu"}, status=404)
        return JsonResponse(manager.start(scene, data.get("signal")), status=202)
    except PermissionError as exc:
        return JsonResponse({"error": str(exc)}, status=403)
    except Http404 as exc:
        return JsonResponse({"error": str(exc)}, status=404)
    except (ValueError, TypeError, AttributeError) as exc:
        return JsonResponse({"error": str(exc)}, status=400)


@csrf_exempt
def live_phase_api(request):
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)
    error = _require_local_control(request, require_json=True)
    if error:
        return error
    data, error = _parse_json_object(request)
    if error:
        return error
    try:
        manager = LiveProcessingManager.get_instance()
        if not manager.set_signal(data):
            return JsonResponse({"error": "Nhận diện trực tiếp chưa hoạt động"}, status=409)
        return JsonResponse(manager.get_status()["signal"])
    except (ValueError, TypeError, AttributeError) as exc:
        return JsonResponse({"error": str(exc)}, status=400)


@csrf_exempt
def live_playback_api(request):
    """Control MP4-as-Live playback: pause, resume, toggle_pause, restart, seek."""
    if request.method != "POST":
        return JsonResponse({"error": "POST required"}, status=405)
    error = _require_local_control(request, require_json=True)
    if error:
        return error
    data, error = _parse_json_object(request)
    if error:
        return error

    manager = LiveProcessingManager.get_instance()
    if manager.source_mode != "mp4" or not manager.is_running():
        return JsonResponse({"error": "Chưa có video MP4 đang phát trực tiếp"}, status=409)

    source = manager.get_active_frame_source()
    action = data.get("action")
    if not isinstance(action, str):
        return JsonResponse({"error": "action must be a string"}, status=400)

    try:
        if action == "pause":
            playback = source.pause()
        elif action == "resume":
            playback = source.resume()
        elif action == "toggle_pause":
            playback = source.toggle_pause()
        elif action == "restart":
            playback = source.restart()
        elif action == "seek":
            if "position_ms" not in data:
                return JsonResponse({"error": "position_ms is required for seek"}, status=400)
            pos_ms, err = _parse_int(data.get("position_ms"), 0, min_value=0)
            if err:
                return err
            playback = source.seek(pos_ms)
        else:
            return JsonResponse(
                {"error": "action must be 'pause', 'resume', 'toggle_pause', 'restart', or 'seek'"},
                status=400,
            )
        return JsonResponse({"playback": playback})
    except (RuntimeError, ValueError, TypeError) as exc:
        return JsonResponse({"error": str(exc)}, status=400)
