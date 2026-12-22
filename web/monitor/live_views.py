"""Live camera, MP4-as-Live streaming, and violation events API views."""
from __future__ import annotations

import json
import time

from django.http import Http404, HttpResponse, JsonResponse, StreamingHttpResponse
from django.views.decorators.csrf import csrf_exempt

from .models import SceneConfigRecord, ViolationEventRecord
from .services.droidcam_service import DroidCamManager
from .services.live_processing_service import LiveProcessingManager


def _require_local_control(request, require_json: bool = False):
    """Shared guard for endpoints that touch the camera, DB mutations, or Arduino USB."""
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


# --- VIOLATION EVENTS APIS ---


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


# --- DROIDCAM & MP4-AS-LIVE APIS ---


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
                manager.start(scene, data.get("signal"), source_mode="mp4", video_filename=source_id),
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
            return JsonResponse({"error": "Chưa có phiên nhận diện dùng đèn web"}, status=409)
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
