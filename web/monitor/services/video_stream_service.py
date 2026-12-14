"""Real-time MP4 file frame provider with Pause, Restart, and Seek controls.

Implements the same frame-source contract as DroidCamManager so LiveProcessingManager
and the MJPEG preview/stream endpoints can consume local MP4 files at full live speed
with zero offline batch wait.
"""
from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Optional, Tuple

import cv2
import numpy as np

from .video_service import get_safe_video_path

MIN_FPS = 1.0
MAX_FPS = 120.0
DEFAULT_FPS = 30.0
MAX_GRAB_SKIP = 4


class VideoStreamSource:
    """Thread-safe local MP4 reader paced at 1x real time with playback controls."""

    _instance: Optional[VideoStreamSource] = None
    _instance_lock = threading.Lock()

    def __init__(self):
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.RLock()
        self._control_event = threading.Event()
        self._seek_done_cond = threading.Condition(self._lock)
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self.filename: str = ""
        self.file_path: Optional[Path] = None
        self.connected: bool = False
        self.is_mock: bool = False
        self.fps: float = DEFAULT_FPS
        self.total_frames: int = 0
        self.duration_ms: int = 0
        self.current_ms: int = 0
        self.paused: bool = False
        self.ended: bool = False
        self.seek_epoch: int = 0
        self.applied_seek_epoch: int = 0
        self.dropped_frames: int = 0

        self.latest_frame: Optional[np.ndarray] = None
        self.latest_timestamp_ms: int = 0
        self.latest_frame_seq: int = 0

        self._cached_jpeg_seq: int = 0
        self._cached_jpeg: Optional[bytes] = None
        self._pending_seek_ms: Optional[int] = None
        self._pending_seek_epoch: int = 0
        self._needs_reanchor: bool = False
        self._open_error: str = ""
        self._ready_event = threading.Event()

    @classmethod
    def get_instance(cls) -> VideoStreamSource:
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def open(self, filename: str, start_paused: bool = False) -> dict:
        """Open a validated MP4 file in DATA_RAW_DIR and wait for the first frame."""
        file_path = get_safe_video_path(filename)
        with self._lifecycle_lock:
            self._stop_unlocked()
            stop_event = threading.Event()
            ready_event = threading.Event()
            control_event = threading.Event()
            with self._lock:
                self._stop_event = stop_event
                self._ready_event = ready_event
                self._control_event = control_event
                self.filename = file_path.name
                self.file_path = file_path
                self.connected = False
                self.fps = DEFAULT_FPS
                self.total_frames = 0
                self.duration_ms = 0
                self.current_ms = 0
                self.paused = bool(start_paused)
                self.ended = False
                self.seek_epoch = 0
                self.applied_seek_epoch = 0
                self.dropped_frames = 0
                self.latest_frame = None
                self.latest_timestamp_ms = 0
                self.latest_frame_seq = 0
                self._cached_jpeg_seq = 0
                self._cached_jpeg = None
                self._pending_seek_ms = None
                self._pending_seek_epoch = 0
                self._needs_reanchor = False
                self._open_error = ""

            worker = threading.Thread(
                target=self._worker,
                args=(file_path, stop_event, ready_event, control_event),
                daemon=True,
            )
            self._thread = worker
            worker.start()

            ready_event.wait(timeout=3.0)
            with self._lock:
                open_error = self._open_error
                is_ready = self.connected and self.latest_frame is not None
            if open_error or not is_ready:
                self._stop_unlocked()
                raise ValueError(open_error or f"Không đọc được khung hình từ video: {file_path.name}")
            return self.get_playback_state()

    def is_active(self) -> bool:
        with self._lock:
            return self.connected and self.latest_frame is not None

    def get_frame_snapshot(self) -> Tuple[Optional[np.ndarray], int, int, int, bool, bool]:
        """Return (frame, frame_seq, video_pos_ms, seek_epoch, paused, ended) atomically."""
        with self._lock:
            return (
                self.latest_frame,
                self.latest_frame_seq,
                self.current_ms,
                self.applied_seek_epoch,
                self.paused,
                self.ended,
            )

    def get_playback_state(self) -> dict:
        with self._lock:
            return {
                "filename": self.filename,
                "current_ms": self.current_ms,
                "duration_ms": self.duration_ms,
                "fps": round(self.fps, 2),
                "paused": self.paused,
                "ended": self.ended,
                "seek_epoch": self.applied_seek_epoch,
            }

    def get_status(self) -> dict:
        """Camera-compatible status dict; paused/ended MP4 stays connected."""
        with self._lock:
            return {
                "connected": self.connected and self.latest_frame is not None,
                "url": self.filename,
                "is_mock": False,
                "frame_age_ms": 0 if (self.connected and self.latest_frame is not None) else -1,
                "dropped_frames": self.dropped_frames,
                "source_type": "mp4",
            }

    def pause(self) -> dict:
        with self._lock:
            if not self.connected:
                raise RuntimeError("Chưa có video MP4 đang chạy")
            self.paused = True
            self._control_event.set()
        return self.get_playback_state()

    def resume(self) -> dict:
        with self._lock:
            if not self.connected:
                raise RuntimeError("Chưa có video MP4 đang chạy")
            should_restart = self.ended
        if should_restart:
            return self.restart()
        with self._lock:
            self.paused = False
            self._needs_reanchor = True
            self._control_event.set()
        return self.get_playback_state()

    def toggle_pause(self) -> dict:
        with self._lock:
            if not self.connected:
                raise RuntimeError("Chưa có video MP4 đang chạy")
            currently_paused = self.paused or self.ended
        return self.resume() if currently_paused else self.pause()

    def seek(self, position_ms: int) -> dict:
        """Seek to position_ms and wait briefly until the worker decodes the target frame."""
        target_ms = max(0, int(position_ms))
        with self._lock:
            if not self.connected:
                raise RuntimeError("Chưa có video MP4 đang chạy")
            if self.duration_ms > 0:
                target_ms = min(target_ms, self.duration_ms)
            self.seek_epoch += 1
            target_epoch = self.seek_epoch
            self._pending_seek_ms = target_ms
            self._pending_seek_epoch = target_epoch
            self.ended = False
            self._control_event.set()
            deadline = time.monotonic() + 0.8
            while self.connected and self.applied_seek_epoch < target_epoch:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._seek_done_cond.wait(timeout=remaining)
        return self.get_playback_state()

    def restart(self) -> dict:
        """Restart playback from 0ms and resume running."""
        with self._lock:
            if not self.connected:
                raise RuntimeError("Chưa có video MP4 đang chạy")
            self.paused = False
            self.ended = False
            self.seek_epoch += 1
            target_epoch = self.seek_epoch
            self._pending_seek_ms = 0
            self._pending_seek_epoch = target_epoch
            self._control_event.set()
            deadline = time.monotonic() + 0.8
            while self.connected and self.applied_seek_epoch < target_epoch:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._seek_done_cond.wait(timeout=remaining)
        return self.get_playback_state()

    def get_latest_jpeg_with_ts(self, wait_timeout: float = 0.0, max_age_ms: int = 0) -> Tuple[Optional[bytes], int]:
        """Return (jpeg_bytes, frame_seq). Frozen frames while paused/ended remain valid."""
        if wait_timeout > 0 and self.latest_frame is None:
            deadline = time.monotonic() + wait_timeout
            while time.monotonic() < deadline:
                with self._lock:
                    if self.latest_frame is not None or not self.connected:
                        break
                time.sleep(0.02)

        with self._lock:
            if not self.connected or self.latest_frame is None:
                return None, 0
            seq = self.latest_frame_seq
            if self._cached_jpeg is not None and self._cached_jpeg_seq == seq:
                return self._cached_jpeg, seq
            frame = self.latest_frame.copy()

        success, buffer = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
        if not success:
            return None, 0
        jpeg_bytes = buffer.tobytes()
        with self._lock:
            if self.latest_frame_seq == seq:
                self._cached_jpeg_seq = seq
                self._cached_jpeg = jpeg_bytes
        return jpeg_bytes, seq

    def get_latest_jpeg(self, wait_timeout: float = 0.0, max_age_ms: int = 0) -> Optional[bytes]:
        jpeg_bytes, _ = self.get_latest_jpeg_with_ts(wait_timeout=wait_timeout, max_age_ms=max_age_ms)
        return jpeg_bytes

    def stop(self) -> None:
        with self._lifecycle_lock:
            self._stop_unlocked()

    def _stop_unlocked(self) -> None:
        self._stop_event.set()
        self._control_event.set()
        with self._lock:
            self._seek_done_cond.notify_all()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None
        with self._lock:
            self.connected = False
            self.paused = False
            self.ended = False
            self.latest_frame = None
            self.latest_timestamp_ms = 0
            self.latest_frame_seq = 0
            self._cached_jpeg_seq = 0
            self._cached_jpeg = None
            self._pending_seek_ms = None

    @staticmethod
    def _seek_capture(
        cap: cv2.VideoCapture,
        target_ms: int,
        fps: float,
        total_frames: int,
    ) -> Tuple[bool, Optional[np.ndarray], int]:
        """Seek cap to target_ms, returning (ok, frame, resolved_frame_idx)."""
        if total_frames > 0:
            target_idx = min(total_frames - 1, max(0, int(round(target_ms * fps / 1000.0))))
            for candidate in (target_idx, max(0, target_idx - 1), max(0, target_idx - 2)):
                cap.set(cv2.CAP_PROP_POS_FRAMES, candidate)
                ok, frame = cap.read()
                if ok and frame is not None:
                    return True, frame, candidate
        cap.set(cv2.CAP_PROP_POS_MSEC, max(0, target_ms))
        ok, frame = cap.read()
        if ok and frame is not None:
            pos_frames = int(round(cap.get(cv2.CAP_PROP_POS_FRAMES) or 0))
            resolved_idx = max(0, pos_frames - 1) if pos_frames > 0 else max(0, int(round(target_ms * fps / 1000.0)))
            return True, frame, resolved_idx
        return False, None, 0

    def _worker(
        self,
        file_path: Path,
        stop_event: threading.Event,
        ready_event: threading.Event,
        control_event: threading.Event,
    ) -> None:
        cap = cv2.VideoCapture(str(file_path))
        try:
            if not cap.isOpened():
                with self._lock:
                    if self._stop_event is stop_event:
                        self._open_error = f"Không mở được file video: {file_path.name}"
                ready_event.set()
                return

            reported_fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
            fps = reported_fps if MIN_FPS <= reported_fps <= MAX_FPS else DEFAULT_FPS
            total_frames = max(0, int(round(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)))

            ok, first_frame = cap.read()
            if not ok or first_frame is None:
                with self._lock:
                    if self._stop_event is stop_event:
                        self._open_error = f"Video rỗng hoặc không giải mã được: {file_path.name}"
                ready_event.set()
                return

            duration_ms = int(round(max(0, total_frames - 1) * 1000.0 / fps)) if total_frames > 1 else (
                int(round(total_frames * 1000.0 / fps)) if total_frames > 0 else 0
            )
            current_frame_idx = 0
            anchor_video_ms = 0.0
            anchor_mono = time.monotonic()

            with self._lock:
                if self._stop_event is stop_event:
                    self.fps = fps
                    self.total_frames = total_frames
                    self.duration_ms = duration_ms
                    self.current_ms = 0
                    self.latest_frame = first_frame
                    self.latest_frame_seq = 1
                    self.latest_timestamp_ms = int(time.time() * 1000)
                    self.connected = True
            ready_event.set()

            frame_period_s = 1.0 / fps
            while not stop_event.is_set():
                with self._lock:
                    pending_seek_ms = self._pending_seek_ms
                    pending_seek_epoch = self._pending_seek_epoch
                    needs_reanchor = self._needs_reanchor
                    paused = self.paused
                    ended = self.ended
                    if pending_seek_ms is not None:
                        self._pending_seek_ms = None
                    if needs_reanchor:
                        self._needs_reanchor = False
                    control_event.clear()

                if pending_seek_ms is not None:
                    ok, frame, resolved_idx = self._seek_capture(cap, pending_seek_ms, fps, total_frames)
                    if stop_event.is_set():
                        break
                    with self._lock:
                        if self._stop_event is stop_event:
                            if ok and frame is not None:
                                current_frame_idx = resolved_idx
                                resolved_ms = int(round(resolved_idx * 1000.0 / fps))
                                if self.duration_ms > 0:
                                    resolved_ms = min(resolved_ms, self.duration_ms)
                                self.current_ms = resolved_ms
                                self.latest_frame = frame
                                self.latest_frame_seq += 1
                                self.latest_timestamp_ms = int(time.time() * 1000)
                                self._cached_jpeg = None
                                anchor_video_ms = float(resolved_ms)
                                anchor_mono = time.monotonic()
                                if total_frames > 0 and resolved_idx >= total_frames - 1 and not self.paused:
                                    self.ended = True
                                    self.paused = True
                            self.applied_seek_epoch = pending_seek_epoch
                            self._seek_done_cond.notify_all()
                    continue

                if needs_reanchor:
                    anchor_video_ms = float(self.current_ms)
                    anchor_mono = time.monotonic()

                if paused or ended:
                    control_event.wait(timeout=0.05)
                    continue

                elapsed_ms = (time.monotonic() - anchor_mono) * 1000.0
                target_video_ms = anchor_video_ms + elapsed_ms
                target_frame_idx = int(target_video_ms * fps / 1000.0)

                if target_frame_idx <= current_frame_idx:
                    next_frame_ms = (current_frame_idx + 1) * 1000.0 / fps
                    wait_s = max(0.002, min(frame_period_s, (next_frame_ms - target_video_ms) / 1000.0))
                    control_event.wait(timeout=wait_s)
                    continue

                delta = target_frame_idx - current_frame_idx
                frame = None
                ok = False
                if delta == 1:
                    ok, frame = cap.read()
                    if ok:
                        current_frame_idx += 1
                elif delta <= MAX_GRAB_SKIP:
                    grabbed = 0
                    for _ in range(delta - 1):
                        if not cap.grab():
                            break
                        grabbed += 1
                    ok, frame = cap.read()
                    if ok:
                        current_frame_idx += grabbed + 1
                        with self._lock:
                            self.dropped_frames += grabbed
                else:
                    if total_frames > 0 and target_frame_idx >= total_frames:
                        target_frame_idx = total_frames - 1
                    cap.set(cv2.CAP_PROP_POS_FRAMES, target_frame_idx)
                    ok, frame = cap.read()
                    if ok:
                        skipped = max(0, target_frame_idx - current_frame_idx - 1)
                        current_frame_idx = target_frame_idx
                        with self._lock:
                            self.dropped_frames += skipped

                if stop_event.is_set():
                    break

                if not ok or frame is None:
                    with self._lock:
                        if self._stop_event is stop_event:
                            self.ended = True
                            self.paused = True
                            if self.duration_ms > 0:
                                self.current_ms = self.duration_ms
                            elif self.current_ms > 0:
                                self.duration_ms = self.current_ms
                    continue

                new_ms = int(round(current_frame_idx * 1000.0 / fps))
                with self._lock:
                    if self._stop_event is stop_event:
                        if self.duration_ms > 0:
                            new_ms = min(new_ms, self.duration_ms)
                        else:
                            self.duration_ms = max(self.duration_ms, new_ms)
                        self.current_ms = new_ms
                        self.latest_frame = frame
                        self.latest_frame_seq += 1
                        self.latest_timestamp_ms = int(time.time() * 1000)
                        if total_frames > 0 and current_frame_idx >= total_frames - 1:
                            self.ended = True
                            self.paused = True
        finally:
            try:
                cap.release()
            except Exception:
                pass
            ready_event.set()
            with self._lock:
                if self._stop_event is stop_event:
                    self.connected = False
                    self._seek_done_cond.notify_all()
