"""Process the latest DroidCam frame without opening a second camera connection."""
from __future__ import annotations

from dataclasses import dataclass
import datetime
import logging
import math
import os
import queue
import threading
import time
from pathlib import Path

import cv2
from django.conf import settings
from django.db import close_old_connections
from django.utils import timezone

from src.traffic_monitor.model_assets import ensure_official_weights
from src.traffic_monitor.traffic_rules.engine import RuleEngine
from src.traffic_monitor.traffic_rules.geometry import bbox_iou, scale_bbox
from src.traffic_monitor.traffic_rules.schemas import SceneConfig, SignalTimeline, TrackFrame

from ..models import RuleRunRecord, SceneConfigRecord, ViolationEventRecord
from .droidcam_service import DroidCamManager
from .video_stream_service import VideoStreamSource
from .video_service import get_safe_video_path
from .arduino_signal_service import ArduinoSignalService
from .evidence_service import render_violation_evidence_from_frame
from .live_signal_timer import LiveSignalTimer, parse_live_signal_config
from .input_optimizer import (
    LIVE_DETECT_CLASSES, LIVE_NEW_TRACK_CONF, LIVE_SMOOTH_ALPHA, MAX_CPU_IMGSZ,
    TABLETOP_PROXY_CLASSES, VEHICLE_CLASSES, ReferenceCarScale, TabletopRoadDetector,
    TrackFilter, adaptive_imgsz, box_in_roi, box_to_frame, is_car_like_crop,
    is_non_vehicle_veto_box, is_usable_tabletop_proxy_box, roi_rect, scene_polygons,
    yolo_input_size,
)

TRACKER_CONFIG = str(Path(__file__).with_name("bytetrack_live.yaml"))
DETECT_CONF = 0.1  # thấp để ByteTrack có box cho bước ghép thứ hai; lọc thật ở TrackFilter
# P1: một lần suy luận lỗi không được tắt nhận diện của cả phiên.
# Thử lại tối đa ngần này khung liên tiếp trên cùng model đã nạp; quá số này thì
# giữ model nhưng dừng gọi suy luận và báo người vận hành khởi động lại nhận diện.
INFERENCE_MAX_CONSECUTIVE_FAILURES = 3
logger = logging.getLogger(__name__)


def is_usable_vehicle_box(bbox: list[int], frame_width: int, frame_height: int) -> bool:
    """Discard invalid or nearly full-frame detections before tracking rules/UI."""
    x1, y1, x2, y2 = bbox
    box_width, box_height = x2 - x1, y2 - y1
    if box_width <= 0 or box_height <= 0 or frame_width <= 0 or frame_height <= 0:
        return False
    if (x1 < 0 or y1 < 0 or x2 > frame_width or y2 > frame_height):
        return False
    # This overhead camera monitors small vehicles on a tabletop/road scene.
    # A single vehicle covering a quarter of the whole view is not usable as
    # a traffic track, even if an off-the-shelf detector calls it a car.
    return box_width * box_height < 0.25 * frame_width * frame_height


@dataclass
class _WorkerState:
    """Mutable per-run state threaded through the live worker loop helpers."""

    start_ms: int
    last_timestamp_ms: int = 0
    last_camera_timestamp: int = 0
    last_frame_seq: int = 0
    last_seek_epoch: int = 0
    last_roi_size: tuple[int, int] | None = None
    model_reset: bool = False
    inference_failures: int = 0
    inference_halted: bool = False
    segment_index: int = 0
    was_paused: bool = False


class _PostProcessError(Exception):
    """Wraps post-inference failure with the stage name for operator diagnostics."""

    def __init__(self, step: str, original: Exception):
        super().__init__(str(original))
        self.step = step
        self.original = original


class LiveProcessingManager:
    _instance = None
    _instance_lock = threading.Lock()

    def __init__(self):
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.RLock()
        self._stop = threading.Event()
        self._thread = None
        self.run_id = None
        self.source_mode = "live"
        self._active_source = None
        self.status = "IDLE"
        self.error = ""
        self.latest_tracks = None
        self.timeline = None
        self.signal_timer = None
        self.signal_warning = ""
        self.event_count = 0
        self.live_violations = []
        self._mp4_saved_fingerprints = []
        self._signal_thread = None
        self._evidence_queue = None
        self._evidence_thread = None
        self._start_monotonic_ms = 0
        self.last_result_monotonic_ms = 0
        self._model_lock = threading.Lock()
        self._prepare_lock = threading.Lock()
        self._model_ready = threading.Event()
        self._model = None
        self._model_error = ""
        self._model_backend = ""
        self._prepare_generation = 0

    def prepare(self):
        """Load weights and warm inference while the user draws the scene."""
        # Chỉ một luồng nạp tại một thời điểm, và không giữ _prepare_lock trong lúc
        # thread nạp cần nó: mỗi lần nạp mang một số thế hệ riêng để lần nạp cũ
        # không ghi đè model mới.
        with self._prepare_lock:
            if self._model == "loading" or (self._model_ready.is_set() and self._model is not None):
                return
            self._model_ready.clear()
            self._model_error = ""
            self._model = "loading"
            self._prepare_generation += 1
            generation = self._prepare_generation
        threading.Thread(target=self._prepare_worker, args=(generation,), daemon=True).start()

    def _prepare_worker(self, generation: int | None = None):
        try:
            os.environ.setdefault("YOLO_CONFIG_DIR", str(settings.BASE_DIR / "outputs" / ".ultralytics"))
            import numpy as np
            import torch
            from ultralytics import YOLO

            device = "cuda:0" if torch.cuda.is_available() else "cpu"
            onnx_path = settings.BASE_DIR / "weights" / "yolov8n.onnx"
            use_onnx = False
            if device == "cpu" and onnx_path.is_file():
                try:
                    import onnxruntime  # noqa: F401
                    use_onnx = True
                except ImportError:
                    use_onnx = False

            if use_onnx:
                model = YOLO(str(onnx_path), task="detect")
                backend = "onnx"
                warmup_imgsz = 640
            else:
                model = YOLO(str(ensure_official_weights("yolov8n.pt")))
                backend = "pytorch"
                warmup_imgsz = 960 if str(device).startswith("cuda") else 640
            model.predict(np.zeros((480, 640, 3), dtype=np.uint8), imgsz=warmup_imgsz, device=device, verbose=False)
            with self._prepare_lock:
                if generation is not None and generation != self._prepare_generation:
                    return  # Một lần nạp mới hơn đã bắt đầu: bỏ kết quả cũ.
                self._model = (model, device)
                self._model_backend = backend
        except Exception as exc:
            with self._prepare_lock:
                if generation is not None and generation != self._prepare_generation:
                    return
                self._model = None
                self._model_error = str(exc)
                self._model_backend = ""
        finally:
            with self._prepare_lock:
                if generation is None or generation == self._prepare_generation:
                    self._model_ready.set()

    @classmethod
    def get_instance(cls):
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def _run_ms(self) -> int:
        """Milliseconds since this run started, on the same clock as frame timestamps."""
        return max(0, int(time.monotonic() * 1000) - self._start_monotonic_ms)

    def get_active_frame_source(self):
        """Return the active frame source (VideoStreamSource for MP4, else DroidCamManager)."""
        with self._lock:
            if self.source_mode == "mp4" and self._active_source is not None:
                return self._active_source
        return DroidCamManager.get_instance()

    @staticmethod
    def _is_duplicate_mp4_event(
        event,
        fingerprints: list[tuple[str, int, list[int]]],
        window_ms: int = 2500,
        max_center_dist_px: float = 80.0,
        min_iou: float = 0.15,
    ) -> bool:
        """Prevent duplicate DB rows when the user seeks backward and replays a violation."""
        bbox = event.bbox_xyxy
        has_box = isinstance(bbox, (list, tuple)) and len(bbox) >= 4
        cx = (bbox[0] + bbox[2]) / 2.0 if has_box else 0.0
        cy = (bbox[1] + bbox[3]) / 2.0 if has_box else 0.0
        for prev_rule, prev_ts, prev_bbox in fingerprints:
            if prev_rule != event.rule_type:
                continue
            if abs(int(event.event_timestamp_ms) - prev_ts) > window_ms:
                continue
            if not has_box or len(prev_bbox) < 4:
                return True
            if bbox_iou(list(bbox), prev_bbox) >= min_iou:
                return True
            pcx = (prev_bbox[0] + prev_bbox[2]) / 2.0
            pcy = (prev_bbox[1] + prev_bbox[3]) / 2.0
            if math.hypot(cx - pcx, cy - pcy) <= max_center_dist_px:
                return True
        return False

    def start(
        self,
        scene_record: SceneConfigRecord,
        signal_config: dict | None = None,
        source_mode: str = "live",
        video_filename: str | None = None,
    ) -> dict:
        with self._lifecycle_lock:
            mode = "mp4" if source_mode == "mp4" else "live"
            if mode == "mp4":
                if not video_filename or not isinstance(video_filename, str):
                    raise ValueError("Thiếu tên file video MP4 để phát trực tiếp.")
                # Validate filename before stopping any running session.
                get_safe_video_path(video_filename)
                parsed_signal = parse_live_signal_config(signal_config) if signal_config is not None else None
            else:
                camera = DroidCamManager.get_instance()
                if not camera.get_status()["connected"]:
                    raise ValueError("Camera chưa có khung hình mới. Hãy kết nối lại trước khi chạy nhận diện.")
                parsed_signal = parse_live_signal_config(signal_config)

            self.stop()
            self.prepare()

            if mode == "mp4":
                source = VideoStreamSource.get_instance()
                source.open(video_filename)
                prefix = "mp4live_"
                video_id = video_filename
                timeline_mode = "web_signal_mp4" if parsed_signal is not None else "unknown"
            else:
                source = DroidCamManager.get_instance()
                prefix = "live_"
                video_id = "live"
                timeline_mode = "live"

            base_run_id = prefix + datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
            run_id = base_run_id
            suffix = 0
            while RuleRunRecord.objects.filter(rule_run_id=run_id).exists():
                suffix += 1
                run_id = f"{base_run_id}_{suffix}"
            timeline = SignalTimeline(
                timeline_id=f"timeline_{run_id}", version=1, video_id=video_id, mode=timeline_mode, changes=[],
            )
            stop_event = threading.Event()
            ev_queue = queue.Queue()
            with self._lock:
                self.run_id = run_id
                self.source_mode = mode
                self._active_source = source
                self.status = "STARTING"
                self.error = ""
                self.latest_tracks = None
                self.timeline = timeline
                self.signal_timer = (
                    LiveSignalTimer(timeline, parsed_signal, now_ms=0) if parsed_signal is not None else None
                )
                self.signal_warning = ""
                self.event_count = 0
                self.live_violations = []
                self._mp4_saved_fingerprints = []
                self._start_monotonic_ms = int(time.monotonic() * 1000)
                self.last_result_monotonic_ms = 0
                self._stop = stop_event
                self._evidence_queue = ev_queue
            self._thread = threading.Thread(
                target=self._worker, args=(run_id, scene_record, source, timeline, stop_event), daemon=True,
            )
            self._signal_thread = (
                threading.Thread(target=self._signal_worker, args=(stop_event,), daemon=True)
                if mode == "live" else None
            )
            self._evidence_thread = threading.Thread(
                target=self._evidence_worker, args=(ev_queue, run_id), daemon=True,
            )
            self._thread.start()
            if self._signal_thread is not None:
                self._signal_thread.start()
            self._evidence_thread.start()
            return self.get_status()

    def stop(self):
        with self._lifecycle_lock:
            was_mp4 = self.source_mode == "mp4"
            active_source = self._active_source
            self._stop.set()
            for thread in (self._thread, self._signal_thread):
                if thread and thread.is_alive():
                    thread.join(timeout=2)
            ev_queue = self._evidence_queue
            ev_thread = self._evidence_thread
            if ev_queue is not None:
                ev_queue.put(None)
            if ev_thread and ev_thread.is_alive():
                ev_thread.join(timeout=3)
            self._thread = None
            self._signal_thread = None
            self._evidence_queue = None
            self._evidence_thread = None
            if was_mp4 and active_source is not None:
                try:
                    active_source.stop()
                except Exception:
                    logger.exception("Failed to stop MP4 video stream source")
            with self._lock:
                self.status = "IDLE"
                self.source_mode = "live"
                self._active_source = None
                self.latest_tracks = None
                self.timeline = None
                self.signal_timer = None
                self.live_violations = []
                self._mp4_saved_fingerprints = []

    def _evidence_worker(self, ev_queue: queue.Queue, run_id: str) -> None:
        """Render evidence JPEGs and insert DB rows asynchronously so YOLO never stalls."""
        try:
            while True:
                item = ev_queue.get()
                if item is None:
                    break
                event, frame_copy, run_record, reference_size, detected_at = item
                try:
                    created = self._save_event(
                        event, frame_copy, run_record, reference_size, detected_at=detected_at
                    )
                    if created:
                        with self._lock:
                            if self.run_id == run_id:
                                self.event_count += 1
                except Exception:
                    logger.exception("Async evidence save failed for event %s", getattr(event, "event_id", "?"))
        finally:
            close_old_connections()

    def is_running(self) -> bool:
        with self._lock:
            has_session = self.signal_timer is not None or self.source_mode == "mp4"
            return has_session and self.status in {"STARTING", "RUNNING"}

    def set_signal(self, signal_config: dict) -> bool:
        """Change the web signal for the active recognition session."""
        signal_config = parse_live_signal_config(signal_config)
        protect_hardware = ArduinoSignalService.get_instance().is_connected()
        with self._lock:
            if self.signal_timer is None or self.status not in {"STARTING", "RUNNING"}:
                return False
            self.signal_timer.configure(
                signal_config, self._run_ms(),
                protect_hardware=self.source_mode == "live" and protect_hardware,
            )
            return True

    def _signal_worker(self, stop_event):
        """Advance the timer and make the Arduino lamps follow it.

        Runs apart from detection so serial I/O never delays YOLO. Serial errors
        only produce a warning: violations always use the timer's phases.
        """
        arduino = ArduinoSignalService.get_instance()
        sent_phase = None
        while not stop_event.is_set():
            with self._lock:
                if self.signal_timer is None:
                    break
                self.signal_timer.advance(self._run_ms())
                phase = self.signal_timer.phase
            if not arduino.is_connected():
                sent_phase = None
            elif phase != sent_phase:
                try:
                    arduino.command(f"MANUAL {phase}")
                    sent_phase = phase
                    with self._lock:
                        self.signal_warning = ""
                except (ConnectionError, OSError, ValueError) as exc:
                    with self._lock:
                        self.signal_warning = f"Arduino không theo được timer: {exc}"
            stop_event.wait(0.05)

    def get_status(self):
        with self._lock:
            mode = self.source_mode
            active_source = self._active_source if mode == "mp4" else None
        source = active_source if active_source is not None else DroidCamManager.get_instance()
        camera_status = source.get_status()
        playback = source.get_playback_state() if (mode == "mp4" and hasattr(source, "get_playback_state")) else None
        with self._lock:
            timer = self.signal_timer
            now_ms = self._run_ms()
            if timer is not None:
                timer.advance(now_ms)
            with self._prepare_lock:
                model_error = self._model_error
                model_loaded = isinstance(self._model, tuple)
                model_ready = self._model_ready.is_set()
                model_backend = self._model_backend
            latest_frame = self.latest_tracks
            if latest_frame is not None and playback is not None:
                latest_frame = {
                    **latest_frame,
                    "paused": playback["paused"],
                    "ended": playback["ended"],
                }
            return {
                "run_id": self.run_id, "status": self.status, "error": self.error,
                "source_type": mode,
                "playback": playback,
                "phase": timer.phase if timer else "UNKNOWN",
                "signal": timer.state(now_ms) if timer else None,
                "signal_warning": self.signal_warning,
                "event_count": self.event_count,
                "live_violations": list(self.live_violations[-200:]),
                "frame": latest_frame,
                "camera": camera_status,
                "detector_warning": model_error,
                "model_ready": model_ready,
                "model_loaded": model_loaded,
                "model_backend": model_backend,
                "result_age_ms": (int(time.monotonic() * 1000) - self.last_result_monotonic_ms)
                if self.last_result_monotonic_ms else -1,
            }

    def _read_source_frame(self, camera, is_mp4_source, state: _WorkerState, track_filter, car_scale, engine, stop_event):
        """Read next frame from MP4 VideoStreamSource or DroidCamManager; returns None if idle."""
        if is_mp4_source:
            source_frame, frame_seq, video_pos_ms, seek_epoch, source_paused, source_ended = camera.get_frame_snapshot()
            if source_frame is None or (frame_seq == state.last_frame_seq and seek_epoch == state.last_seek_epoch):
                stop_event.wait(0.015)
                return None
            if seek_epoch != state.last_seek_epoch:
                # Seek / restart: reset track state & rule engine cleanly so
                # jumping across timestamps never triggers false violations,
                # while keeping monotonic IDs and learned car scale intact.
                track_filter.clear(reset_ids=False)
                engine.reset()
                state.model_reset = False
                state.segment_index += 1
                state.last_timestamp_ms = 0
                state.last_seek_epoch = seek_epoch
            state.last_frame_seq = frame_seq
            timestamp_ms = max(state.last_timestamp_ms, int(video_pos_ms), 0)
            state.last_timestamp_ms = timestamp_ms
            return source_frame, timestamp_ms, 0, seek_epoch, source_paused, source_ended

        with camera._lock:
            camera_timestamp = camera.latest_timestamp_ms
            source_frame = camera.latest_frame
        if (source_frame is None or camera_timestamp == state.last_camera_timestamp
                or int(time.time() * 1000) - camera_timestamp > 2000):
            stop_event.wait(0.01)
            return None
        if state.last_camera_timestamp and camera_timestamp - state.last_camera_timestamp > 3000:
            # A reconnect starts a fresh local-ID space and rule segment.
            track_filter.clear(reset_ids=False)
            car_scale.clear()
            state.model_reset = False
            state.segment_index += 1
        state.last_camera_timestamp = camera_timestamp
        with self._lock:
            timer = self.signal_timer
            if timer is not None:
                timer.advance(self._run_ms())
            paused = timer is not None and timer.paused
        if paused != state.was_paused:
            # A new rule segment prevents a crossing during manual control
            # from becoming a violation when enforcement resumes. YOLO keeps tracking.
            engine.reset()
            state.segment_index += 1
        state.was_paused = paused
        # Mốc của frame là lúc camera nhận ảnh (trừ đi tuổi của frame), cùng đồng hồ
        # monotonic với các lần đổi pha đèn; không dùng lúc YOLO xử lý xong.
        frame_age_ms = max(0, int(time.time() * 1000) - camera_timestamp)
        timestamp_ms = max(state.last_timestamp_ms, int(time.monotonic() * 1000) - frame_age_ms - state.start_ms, 0)
        state.last_timestamp_ms = timestamp_ms
        return source_frame, timestamp_ms, frame_age_ms, 0, False, False

    def _run_model_inference(self, model_pair, model_backend, source_frame, roi, roi_polygons, state: _WorkerState, stop_event):
        """Crop ROI, select adaptive imgsz, and run YOLO predict/track inside _model_lock."""
        model, device = model_pair
        use_direct = callable(getattr(model, "predict", None)) and (
            model_backend in ("onnx", "pytorch") or not callable(getattr(model, "track", None))
        )
        rx1, ry1, rx2, ry2 = roi
        roi_size = (rx2 - rx1, ry2 - ry1)
        if state.last_roi_size is not None and roi_size != state.last_roi_size:
            state.model_reset = False
        state.last_roi_size = roi_size
        yolo_size = yolo_input_size(roi_size[0], roi_size[1])
        yolo_width, yolo_height = yolo_size
        # CPU: imgsz bám kích thước ROI thực tế (640..800) để nhanh gần gấp đôi
        # 960 mà vẫn giữ độ nét cho xe mô hình; GPU dùng 960.
        imgsz = (
            960 if str(device).startswith("cuda")
            else adaptive_imgsz(yolo_width, yolo_height, max_side=MAX_CPU_IMGSZ)
        )
        yolo_frame = cv2.resize(source_frame[ry1:ry2, rx1:rx2], yolo_size, interpolation=cv2.INTER_AREA)
        detect_classes = LIVE_DETECT_CLASSES if roi_polygons else list(VEHICLE_CLASSES)

        infer_started = time.perf_counter()
        with self._model_lock:
            if stop_event.is_set():
                return None
            if use_direct:
                if roi_polygons:
                    # Đọc đủ 80 class COCO (~0 ms phụ trội) để veto tay/chai/cốc/sách/điện thoại thật.
                    result = model.predict(
                        yolo_frame, conf=DETECT_CONF, imgsz=imgsz,
                        agnostic_nms=False, device=device, verbose=False,
                    )[0]
                else:
                    result = model.predict(
                        yolo_frame, classes=detect_classes, conf=DETECT_CONF,
                        imgsz=imgsz, agnostic_nms=True, device=device, verbose=False,
                    )[0]
            else:
                if not state.model_reset:
                    for tracker in getattr(getattr(model, "predictor", None), "trackers", []):
                        tracker.reset()
                    state.model_reset = True
                result = model.track(
                    yolo_frame, persist=True, tracker=TRACKER_CONFIG, classes=detect_classes,
                    conf=DETECT_CONF, imgsz=imgsz, agnostic_nms=True, device=device, verbose=False,
                )[0]
        inference_ms = round((time.perf_counter() - infer_started) * 1000)
        return result, inference_ms, use_direct, yolo_size

    @staticmethod
    def _extract_frame_tracks(
        result, use_direct, yolo_size, roi, roi_polygons, source_frame, timestamp_ms,
        road_detector, car_scale, track_filter,
    ):
        """Filter vehicle/proxy/veto detections, run surface detector, and update TrackFilter."""
        height, width = source_frame.shape[:2]
        yolo_width, yolo_height = yolo_size
        yolo_tracks = []
        yolo_detections = []
        rejected_box_count = 0
        unconfirmed_count = 0
        surface_detection_count = 0
        step = "collect_boxes"
        try:
            boxes = result.boxes
            raw_box_count = len(boxes) if boxes is not None else 0
            without_track_id = (
                0 if use_direct
                else (raw_box_count if boxes is not None and boxes.id is None else 0)
            )
            bright_road = bool(roi_polygons) and road_detector.is_bright_road(source_frame, roi_polygons)
            vehicle_raw, proxy_raw, non_vehicle_raw = [], [], []
            if boxes is not None:
                for box in boxes:
                    yolo_box = [int(round(v)) for v in box.xyxy[0].tolist()]
                    cls_id = int(box.cls.item())
                    conf = float(box.conf.item())
                    raw_id = None if (use_direct or box.id is None) else int(box.id.item())
                    if cls_id in VEHICLE_CLASSES:
                        vehicle_raw.append((yolo_box, cls_id, conf, raw_id))
                    elif cls_id in TABLETOP_PROXY_CLASSES:
                        proxy_raw.append((yolo_box, cls_id, conf, raw_id))
                    else:
                        non_vehicle_raw.append((yolo_box, cls_id, conf, raw_id))

            # Bước A: Xe thật (car/motorcycle/bus/truck) ưu tiên cao nhất + khử trùng lặp nội bộ.
            frame_detections = []
            vehicle_raw.sort(key=lambda item: item[2], reverse=True)
            for yolo_box, cls_id, conf, raw_id in vehicle_raw:
                if not is_usable_vehicle_box(yolo_box, yolo_width, yolo_height):
                    rejected_box_count += 1
                    continue
                mapped_box = box_to_frame(yolo_box, yolo_size, roi)
                if not box_in_roi(mapped_box, roi_polygons):
                    rejected_box_count += 1
                    continue
                if any(bbox_iou(mapped_box, d["bbox_xyxy"]) >= 0.50 for d in frame_detections):
                    continue
                if conf >= 0.35:
                    car_scale.observe(mapped_box, width, height)
                x1, y1, x2, y2 = mapped_box
                frame_detections.append({
                    "raw_id": raw_id,
                    "vehicle_type": result.names[cls_id],
                    "class_confidence": conf,
                    "bbox_xyxy": mapped_box,
                    "point": [(x1 + x2) // 2, y2],
                })

            # Bước B: Proxy (cell phone/mouse/remote/suitcase) siết kích thước + cấu trúc lõi xe;
            # nếu là điện thoại/chuột/remote thật (bị từ chối) -> đẩy vào veto_boxes.
            veto_boxes: list[list[int]] = []
            accepted_vehicles = list(frame_detections)
            proxy_raw.sort(key=lambda item: item[2], reverse=True)
            for yolo_box, cls_id, conf, raw_id in proxy_raw:
                mapped_box = box_to_frame(yolo_box, yolo_size, roi)
                if not roi_polygons or not box_in_roi(mapped_box, roi_polygons):
                    rejected_box_count += 1
                    continue
                usable = is_usable_tabletop_proxy_box(yolo_box, yolo_width, yolo_height, conf)
                if usable and bright_road:
                    usable = is_car_like_crop(source_frame, mapped_box) and car_scale.matches(mapped_box, width, height)
                overlaps_veh = next(
                    (d for d in accepted_vehicles if bbox_iou(mapped_box, d["bbox_xyxy"]) >= 0.35),
                    None,
                )
                if usable:
                    if overlaps_veh is not None:
                        overlaps_veh["class_confidence"] = max(overlaps_veh["class_confidence"], conf)
                        continue
                    if any(bbox_iou(mapped_box, d["bbox_xyxy"]) >= 0.45 for d in frame_detections):
                        continue
                    x1, y1, x2, y2 = mapped_box
                    frame_detections.append({
                        "raw_id": raw_id,
                        "vehicle_type": "car",
                        "class_confidence": conf,
                        "bbox_xyxy": mapped_box,
                        "point": [(x1 + x2) // 2, y2],
                    })
                else:
                    rejected_box_count += 1
                    if conf >= 0.22 and not any(bbox_iou(mapped_box, d["bbox_xyxy"]) >= 0.30 for d in accepted_vehicles):
                        veto_boxes.append(mapped_box)

            # Bước C: Negative Class Veto cho 72 lớp phi-phương-tiện (tay/người, chai, cốc, sách, kéo...).
            for yolo_box, cls_id, conf, _ in non_vehicle_raw:
                mapped_box = box_to_frame(yolo_box, yolo_size, roi)
                if not is_non_vehicle_veto_box(cls_id, conf, mapped_box, width, height):
                    continue
                if any(bbox_iou(mapped_box, d["bbox_xyxy"]) >= 0.30 for d in accepted_vehicles):
                    continue
                veto_boxes.append(mapped_box)
            veto_box_count = len(veto_boxes)

            step = "surface_detection"
            if roi_polygons:
                surface_boxes = road_detector.detect(
                    source_frame,
                    roi_polygons,
                    exclude_boxes=[d["bbox_xyxy"] for d in frame_detections] + veto_boxes,
                    reference_scale=car_scale.reference(),
                )
                surface_detection_count = len(surface_boxes)
                for sbox in surface_boxes:
                    frame_detections.append({
                        "raw_id": None,
                        "vehicle_type": "car",
                        "class_confidence": LIVE_NEW_TRACK_CONF,
                        "bbox_xyxy": sbox,
                        "point": [(sbox[0] + sbox[2]) // 2, sbox[3]],
                        "detector": "surface",
                    })

            # Một lần cho cả frame: gán/ghép ID trực tiếp từ Frame 1 khi use_direct=True.
            step = "track_update"
            states = track_filter.update_frame(
                frame_detections, timestamp_ms, frame=source_frame, direct_tracking=use_direct,
            )
            step = "build_tracks"
            for detection, track_state in zip(frame_detections, states):
                displayed = {
                    "vehicle_type": detection["vehicle_type"],
                    "class_confidence": detection["class_confidence"],
                    "bbox_xyxy": detection["bbox_xyxy"],
                }
                if track_state["track_id"] is None:
                    yolo_detections.append(displayed)
                    continue
                if not track_state["confirmed"]:
                    unconfirmed_count += 1
                    if not use_direct:
                        yolo_detections.append(displayed)
                        continue
                    if detection.get("detector") == "surface":
                        continue
                yolo_tracks.append({
                    "track_id": track_state["track_id"],
                    "track_source": "yolo",
                    "vehicle_type": track_state["vehicle_type"],
                    "class_confidence": detection["class_confidence"],
                    "bbox_xyxy": detection["bbox_xyxy"],
                    "ground_point_xy": track_state["ground_point_xy"],
                    "trajectory_xy": track_state["trajectory_xy"],
                    "velocity_px_per_ms": track_state.get("velocity_px_per_ms", [0.0, 0.0]),
                    "confirmed": bool(track_state["confirmed"]),
                    "track_quality": "confirmed" if track_state["confirmed"] else "tentative",
                    "observation_kind": "detection",
                })
        except Exception as exc:
            raise _PostProcessError(step, exc) from exc

        counts = {
            "raw_boxes": raw_box_count,
            "without_track_id": without_track_id,
            "rejected_boxes": rejected_box_count,
            "veto_boxes": veto_box_count,
            "unconfirmed_tracks": unconfirmed_count,
            "surface_detections": surface_detection_count,
        }
        return yolo_tracks, yolo_detections, counts

    def _update_inference_health(
        self, state: _WorkerState, inference_attempted: bool,
        inference_error, post_error_step, model_pair,
    ) -> bool:
        """Track consecutive inference errors, clear recovered warnings, and return frame_failed."""
        if inference_error is not None:
            state.inference_failures += 1
            if state.inference_failures >= INFERENCE_MAX_CONSECUTIVE_FAILURES:
                state.inference_halted = True
                warning = (
                    f"Nhận diện lỗi liên tiếp {state.inference_failures} lần. "
                    "Hãy khởi động lại nhận diện để thử lại."
                )
            else:
                warning = (
                    f"Lỗi suy luận tạm thời ({state.inference_failures}/"
                    f"{INFERENCE_MAX_CONSECUTIVE_FAILURES}): {inference_error}"
                )
            with self._prepare_lock:
                if isinstance(self._model, tuple):
                    self._model_error = warning
        elif inference_attempted and post_error_step is None:
            # Một lần suy luận hợp lệ (kể cả 0 xe) là phục hồi: tự hết cảnh báo.
            state.inference_failures = 0
            with self._prepare_lock:
                if isinstance(self._model, tuple) and self._model_error:
                    self._model_error = ""
        # Khung lỗi không được chấm luật hay vẽ box cũ: chỉ box của khung này mới dùng được.
        return bool(
            inference_error is not None
            or post_error_step is not None
            or (model_pair is not None and not inference_attempted)
        )

    def _record_and_enqueue_violations(
        self, run_id, events, tracks, timestamp_ms, processing_size,
        scene, source_frame, run_record, is_mp4_source,
    ) -> None:
        """Map violation boxes to current frame, deduplicate MP4 replays, and queue evidence saves."""
        current_boxes = {track["track_id"]: track["bbox_xyxy"] for track in tracks}
        detected_at = timezone.now()
        known_ids = {item["event_id"] for item in self.live_violations}
        new_live_items = []
        events_to_persist = []
        for event in events:
            if event.track_id in current_boxes:
                # Evidence is taken from this frame, so its box and time
                # must refer to this frame rather than the first warning.
                event.bbox_xyxy = scale_bbox(
                    current_boxes[event.track_id], processing_size, scene.reference_size,
                )
                event.event_timestamp_ms = timestamp_ms
            if event.event_id not in known_ids:
                known_ids.add(event.event_id)
                new_live_items.append({
                    "event_id": event.event_id,
                    "segment_id": event.segment_id,
                    "rule_type": event.rule_type,
                    "track_id": event.track_id,
                    "vehicle_type": event.vehicle_type,
                    "event_timestamp_ms": event.event_timestamp_ms,
                    "detected_at": detected_at.isoformat(),
                    "reason": event.reason,
                    "review_status": "pending",
                })
            if is_mp4_source and self._is_duplicate_mp4_event(event, self._mp4_saved_fingerprints):
                continue
            if is_mp4_source:
                self._mp4_saved_fingerprints.append(
                    (event.rule_type, int(event.event_timestamp_ms), list(event.bbox_xyxy))
                )
            events_to_persist.append(event)
        if new_live_items:
            with self._lock:
                if self.run_id == run_id:
                    self.live_violations.extend(new_live_items)
        if not events_to_persist:
            return
        ev_queue = self._evidence_queue
        if ev_queue is not None:
            ev_frame = source_frame.copy()
            for event in events_to_persist:
                ev_queue.put((event, ev_frame, run_record, scene.reference_size, detected_at))
        else:
            for event in events_to_persist:
                if self._save_event(
                    event, source_frame, run_record, scene.reference_size, detected_at=detected_at
                ):
                    with self._lock:
                        self.event_count += 1

    def _worker(self, run_id, scene_record, camera, timeline, stop_event):
        close_old_connections()
        try:
            scene = SceneConfig.from_dict(scene_record.to_dict())
            engine = RuleEngine.for_live(scene, timeline, rule_run_id=run_id)
            run_record = RuleRunRecord.objects.create(rule_run_id=run_id, scene_config=scene_record)
            track_filter = TrackFilter(
                min_frames=2, smooth_points=1, smooth_alpha=LIVE_SMOOTH_ALPHA,
                new_track_conf=LIVE_NEW_TRACK_CONF,
            )
            road_detector = TabletopRoadDetector()
            car_scale = ReferenceCarScale()
            roi_cache = {}  # kích thước frame -> (polygons, rect); camera có thể đổi độ phân giải khi nối lại
            state = _WorkerState(start_ms=self._start_monotonic_ms)
            frame_index = 0
            is_mp4_source = hasattr(camera, "get_frame_snapshot")

            while not stop_event.is_set():
                frame_sample = self._read_source_frame(
                    camera, is_mp4_source, state, track_filter, car_scale, engine, stop_event,
                )
                if frame_sample is None:
                    continue
                source_frame, timestamp_ms, frame_age_ms, seek_epoch, source_paused, source_ended = frame_sample
                # MP4 seeks use the clip's time. The web signal keeps running on the session clock.
                signal_timestamp_ms = self._run_ms() if is_mp4_source else timestamp_ms
                if is_mp4_source:
                    with self._lock:
                        if self.signal_timer is not None:
                            self.signal_timer.advance(signal_timestamp_ms)
                        paused = timeline.get_phase_at(signal_timestamp_ms) == "ALL_YELLOW"
                    if paused != state.was_paused:
                        engine.reset()
                        state.segment_index += 1
                        state.was_paused = paused
                track_filter.next_frame()
                source_h, source_w = source_frame.shape[:2]
                processing_size = [source_w, source_h]
                if (source_w, source_h) not in roi_cache:
                    polygons = scene_polygons(scene, processing_size)
                    roi_cache[(source_w, source_h)] = (polygons, roi_rect(polygons, processing_size))
                roi_polygons, roi = roi_cache[(source_w, source_h)]

                yolo_tracks, yolo_detections = [], []
                counts = {
                    "raw_boxes": 0, "without_track_id": 0, "rejected_boxes": 0,
                    "veto_boxes": 0, "unconfirmed_tracks": 0, "surface_detections": 0,
                }
                inference_ms = 0
                model_backend = ""
                if self._model_ready.is_set():
                    with self._prepare_lock:
                        model_pair = self._model if isinstance(self._model, tuple) else None
                        model_backend = self._model_backend
                else:
                    model_pair = None

                inference_attempted = False
                inference_error = None
                post_error_step = None
                if model_pair is not None and not state.inference_halted:
                    inference_attempted = True
                    try:
                        infer_out = self._run_model_inference(
                            model_pair, model_backend, source_frame, roi, roi_polygons, state, stop_event,
                        )
                        if infer_out is None:
                            break
                        result, inference_ms, use_direct, yolo_size = infer_out
                        yolo_tracks, yolo_detections, counts = self._extract_frame_tracks(
                            result, use_direct, yolo_size, roi, roi_polygons, source_frame,
                            timestamp_ms, road_detector, car_scale, track_filter,
                        )
                    except _PostProcessError as exc:
                        post_error_step = exc.step
                        logger.exception("YOLO live post-processing failed at step %s", exc.step)
                        with self._prepare_lock:
                            self._model_error = f"Lỗi xử lý sau suy luận tại bước {exc.step}: {exc.original}"
                    except Exception as exc:
                        # Lỗi suy luận thoáng qua: giữ model để thử lại ở khung mới.
                        inference_error = exc
                        logger.warning("YOLO live inference failed: %s", exc)

                frame_failed = self._update_inference_health(
                    state, inference_attempted, inference_error, post_error_step, model_pair,
                )
                if frame_failed:
                    yolo_tracks, yolo_detections = [], []
                    inference_ms = 0
                    counts = {k: 0 for k in counts}

                tracks = [] if frame_failed else yolo_tracks + track_filter.coasted_tracks(
                    timestamp_ms,
                    frame_size=processing_size,
                    roi_polygons=roi_polygons,
                    frame=source_frame,
                    active_boxes=[t["bbox_xyxy"] for t in yolo_tracks],
                )
                frame_data = {
                    "camera_id": "CAM_01", "frame_index": frame_index,
                    "segment_id": f"seg{state.segment_index}",
                    "video_timestamp_ms": timestamp_ms, "processing_size": processing_size,
                    "inference_ms": 0 if (source_paused or source_ended) else inference_ms,
                    "frame_age_ms": 0 if (source_paused or source_ended) else frame_age_ms,
                    "paused": bool(source_paused),
                    "ended": bool(source_ended),
                    "seek_epoch": seek_epoch,
                    "roi_xyxy": list(roi),
                    "tracks": tracks,
                    "yolo_detections": yolo_detections,
                    "detection_stats": {
                        **counts,
                        "motion_tracks": 0,
                        "yolo_tracks": len(yolo_tracks),
                        "yolo_detections": len(yolo_detections),
                    },
                }
                with self._lock:
                    if stop_event.is_set() or self.run_id != run_id:
                        break
                    self.latest_tracks = frame_data
                    self.last_result_monotonic_ms = int(time.monotonic() * 1000)
                    self.status = "RUNNING"
                    if self.signal_timer is not None:
                        self.signal_timer.advance(self._run_ms())
                        enforcement_paused = (
                            self.signal_timer.paused
                            or timeline.get_phase_at(signal_timestamp_ms) == "ALL_YELLOW"
                        )
                    else:
                        enforcement_paused = False
                    if enforcement_paused or frame_failed:
                        events = []
                    else:
                        rule_frame = TrackFrame.from_dict(frame_data)
                        if is_mp4_source:
                            rule_frame.signal_timestamp_ms = signal_timestamp_ms
                        events = engine.process_frame(rule_frame)
                if events:
                    self._record_and_enqueue_violations(
                        run_id, events, tracks, timestamp_ms, processing_size,
                        scene, source_frame, run_record, is_mp4_source,
                    )
                frame_index += 1
        except Exception as exc:
            with self._lock:
                if self.run_id == run_id:
                    self.status = "FAILED"
                    self.error = str(exc)
        finally:
            close_old_connections()

    @staticmethod
    def _save_event(event, frame, run_record, reference_size=None, *, detected_at=None) -> bool:
        """Write evidence shared with MP4 analysis; returns True for a new record."""
        full_url, crop_url = render_violation_evidence_from_frame(
            frame=frame,
            event_id=event.event_id,
            timestamp_ms=event.event_timestamp_ms,
            track_id=event.track_id,
            bbox_xyxy=event.bbox_xyxy,
            rule_type=event.rule_type,
            reference_size=reference_size,
        )
        _, created = ViolationEventRecord.objects.get_or_create(event_id=event.event_id, defaults={
            "rule_run": run_record, "segment_id": event.segment_id,
            "rule_type": event.rule_type, "track_id": event.track_id,
            "vehicle_type": event.vehicle_type,
            "event_timestamp_ms": event.event_timestamp_ms,
            "detected_at": detected_at,
            "bbox_xyxy": event.bbox_xyxy,
            "scene_config_version": event.scene_config_version,
            "signal_source": event.signal_source, "reason": event.reason,
            "full_image_path": full_url,
            "crop_image_path": crop_url,
        })
        return created
