"""Subprocess tracking job execution service.
Strictly 1 CPU job at a time, mapping --output/--output-dir without --show.
"""
from __future__ import annotations

import datetime
import subprocess
import sys
import threading
from typing import Optional

from django.conf import settings
from django.db import IntegrityError, close_old_connections
from django.http import Http404
from django.utils import timezone

from ..models import TrackingJob
from .video_service import get_safe_video_path

MIN_WIDTH, MAX_WIDTH = 160, 3840
MIN_TILE_IMGSZ, MAX_TILE_IMGSZ = 160, 1920
VALID_ALGORITHMS = frozenset({"1", "2", "3"})
MAX_LOG_CHARS = 20_000


class JobManager:
    _lock = threading.Lock()
    _state_lock = threading.Lock()
    _active_job_id: Optional[str] = None
    _live_job_ids: set[str] = set()

    @classmethod
    def get_active_job_id(cls) -> Optional[str]:
        return cls._active_job_id

    @classmethod
    def reconcile_stale_jobs(cls) -> int:
        """Mark leftover QUEUED/RUNNING DB rows from a previous server process as FAILED."""
        with cls._state_lock:
            live_ids = set(cls._live_job_ids)
            if cls._active_job_id:
                live_ids.add(cls._active_job_id)
        stale_qs = TrackingJob.objects.filter(status__in=("QUEUED", "RUNNING"))
        if live_ids:
            stale_qs = stale_qs.exclude(job_id__in=live_ids)
        return stale_qs.update(
            status="FAILED",
            error_text="Tác vụ bị gián đoạn khi máy chủ khởi động lại",
            finished_at=timezone.now(),
        )

    @classmethod
    def start_job(
        cls,
        source_name: str,
        algorithm: str = "3",
        width: int = 1280,
        tile_imgsz: int = 640,
    ) -> TrackingJob:
        cls.reconcile_stale_jobs()
        algo = str(algorithm)
        if algo not in VALID_ALGORITHMS:
            raise ValueError("algorithm must be '1', '2', or '3'")
        width = int(width)
        tile_imgsz = int(tile_imgsz)
        if not MIN_WIDTH <= width <= MAX_WIDTH:
            raise ValueError(f"width must be between {MIN_WIDTH} and {MAX_WIDTH}")
        if not MIN_TILE_IMGSZ <= tile_imgsz <= MAX_TILE_IMGSZ:
            raise ValueError(f"tile_imgsz must be between {MIN_TILE_IMGSZ} and {MAX_TILE_IMGSZ}")
        try:
            source_path = get_safe_video_path(source_name)
        except Http404 as exc:
            raise FileNotFoundError(f"Source file not found: {source_name}") from exc

        job = None
        with cls._state_lock:
            for _ in range(5):
                base_run_id = f"run_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:-3]}"
                run_id = base_run_id
                suffix = 0
                while TrackingJob.objects.filter(job_id=run_id).exists() or run_id in cls._live_job_ids:
                    suffix += 1
                    run_id = f"{base_run_id}_{suffix}"
                output_dir = settings.BASE_DIR / "outputs" / "runs" / run_id
                output_dir.mkdir(parents=True, exist_ok=True)
                try:
                    job = TrackingJob.objects.create(
                        job_id=run_id,
                        source_path=str(source_path),
                        algorithm=algo,
                        width=width,
                        tile_imgsz=tile_imgsz,
                        status="QUEUED",
                        output_dir=str(output_dir),
                    )
                    cls._live_job_ids.add(job.job_id)
                    break
                except IntegrityError:
                    continue
        if job is None:
            raise RuntimeError("Could not allocate a unique tracking job ID")

        # Launch in background worker thread
        t = threading.Thread(target=cls._run_worker, args=(job.job_id,), daemon=True)
        t.start()
        return job

    @classmethod
    def _run_worker(cls, job_id: str) -> None:
        close_old_connections()
        with cls._lock:
            cls._active_job_id = job_id
            job = TrackingJob.objects.get(job_id=job_id)
            job.status = "RUNNING"
            job.save()

            project_root = settings.BASE_DIR
            venv_py = project_root / ".venv" / "Scripts" / "python.exe"
            py_exe = str(venv_py) if venv_py.is_file() else sys.executable

            src_dir = project_root / "src" / "traffic_monitor"

            # Command mapping per prompt contract
            if job.algorithm == "1":
                script = str(src_dir / "tiled_yolo11_camera.py")
                cmd = [
                    py_exe,
                    script,
                    "--source",
                    job.source_path,
                    "--output-dir",
                    job.output_dir,
                    "--width",
                    str(job.width),
                    "--tile-imgsz",
                    str(job.tile_imgsz),
                ]
            elif job.algorithm == "2":
                script = str(src_dir / "motion_camera.py")
                cmd = [
                    py_exe,
                    script,
                    "--source",
                    job.source_path,
                    "--output",
                    job.output_dir,
                    "--width",
                    str(job.width),
                ]
            else:  # Default algo 3: YOLOv8n baseline
                script = str(src_dir / "yolo_camera.py")
                cmd = [
                    py_exe,
                    script,
                    "--source",
                    job.source_path,
                    "--output",
                    job.output_dir,
                    "--width",
                    str(job.width),
                ]

            try:
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    cwd=str(project_root),
                )
                stdout, stderr = proc.communicate()

                job.log_text = (stdout or "")[-MAX_LOG_CHARS:]
                if proc.returncode == 0:
                    job.status = "DONE"
                else:
                    job.status = "FAILED"
                    job.error_text = stderr or f"Process exited with code {proc.returncode}"
            except Exception as e:
                job.status = "FAILED"
                job.error_text = str(e)
            finally:
                job.finished_at = timezone.now()
                job.save()
                with cls._state_lock:
                    cls._live_job_ids.discard(job_id)
                cls._active_job_id = None
                close_old_connections()
