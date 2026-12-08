"""Evidence capture service.
Extracts 1 panoramic full-frame image with vehicle box/ID + 1 vehicle crop image.
"""
from __future__ import annotations

from pathlib import Path
from typing import List, Optional, Tuple

import cv2
import numpy as np
from django.conf import settings

try:
    from PIL import Image, ImageDraw, ImageFont
except Exception:  # pragma: no cover - Pillow is optional at runtime
    Image = ImageDraw = ImageFont = None

RULE_LABELS = {
    "wrong_way": "Ngược Chiều",
    "lane_encroachment": "Lấn Vạch",
    "red_light": "Vượt Đèn Đỏ",
}

ASCII_RULE_LABELS = {
    "wrong_way": "Nguoc Chieu",
    "lane_encroachment": "Lan Vach",
    "red_light": "Vuot Den Do",
}

FONT_CANDIDATES = (
    r"C:\Windows\Fonts\arial.ttf",
    r"C:\Windows\Fonts\segoeui.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)


def violation_rule_label(rule_type: str) -> str:
    return RULE_LABELS.get(rule_type, "Vượt Đèn Đỏ")


def _load_font(size: int = 18):
    if ImageFont is None:
        return None
    for path in FONT_CANDIDATES:
        try:
            return ImageFont.truetype(path, size)
        except (OSError, IOError):
            continue
    return None


def _clamp_box(bbox_xyxy, width: int, height: int) -> Tuple[int, int, int, int]:
    x1, y1, x2, y2 = [int(round(float(v))) for v in bbox_xyxy]
    x1 = max(0, min(width - 1, x1))
    y1 = max(0, min(height - 1, y1))
    x2 = max(x1 + 1, min(width, x2))
    y2 = max(y1 + 1, min(height, y2))
    return x1, y1, x2, y2


def _scale_bbox_to_frame(bbox_xyxy, reference_size, width: int, height: int) -> List[int]:
    """Map rule-space coordinates (reference_size) onto the source frame pixels."""
    if reference_size:
        try:
            ref_w, ref_h = int(reference_size[0]), int(reference_size[1])
        except (TypeError, ValueError, IndexError):
            ref_w, ref_h = 0, 0
        if ref_w > 0 and ref_h > 0:
            x1, y1, x2, y2 = bbox_xyxy
            return [
                int(round(x1 * width / ref_w)),
                int(round(y1 * height / ref_h)),
                int(round(x2 * width / ref_w)),
                int(round(y2 * height / ref_h)),
            ]
    return [int(round(float(v))) for v in bbox_xyxy]


def _write_jpeg(path: Path, image) -> bool:
    """Encode frame as JPEG and write via Path.write_bytes (safe for Unicode paths on Windows)."""
    ok, buf = cv2.imencode(".jpg", image)
    if not ok or buf is None:
        return False
    try:
        path.write_bytes(buf.tobytes())
        return True
    except OSError:
        return False


def _draw_label_pillow(annotated, x1: int, y1: int, label: str, ascii_label: str | None = None):
    """Draw a crisp Unicode (Vietnamese) label with Pillow, falling back to OpenCV."""
    font = _load_font(18)
    if font is None:
        fallback_text = ascii_label or label.encode("ascii", errors="ignore").decode("ascii")
        (tw, th), _ = cv2.getTextSize(fallback_text, cv2.FONT_HERSHEY_SIMPLEX, 0.7, 2)
        h_img, w_img = annotated.shape[:2]
        badge_h = th + 8
        if y1 >= badge_h:
            box_top = y1 - badge_h
            box_bottom = y1
        else:
            box_top = 0
            box_bottom = min(h_img, badge_h)
        box_left = max(0, min(x1, w_img - 1))
        box_right = min(w_img, box_left + tw + 6)
        cv2.rectangle(annotated, (box_left, box_top), (max(box_left + 1, box_right), max(box_top + 1, box_bottom)), (0, 0, 255), -1)
        cv2.putText(
            annotated,
            fallback_text,
            (box_left + 3, max(th + 2, box_bottom - 4)),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.7,
            (255, 255, 255),
            2,
            cv2.LINE_AA,
        )
        return annotated

    rgb = cv2.cvtColor(annotated, cv2.COLOR_BGR2RGB)
    image = Image.fromarray(rgb)
    draw = ImageDraw.Draw(image)
    bounds = draw.textbbox((0, 0), label, font=font)
    text_w = bounds[2] - bounds[0]
    text_h = bounds[3] - bounds[1]
    pad = 4
    badge_h = text_h + 2 * pad
    if y1 >= badge_h:
        box_top = y1 - badge_h
        box_bottom = y1
    else:
        box_top = 0
        box_bottom = min(image.height, badge_h)
    box_right = min(image.width, x1 + text_w + 2 * pad)
    box_left = max(0, min(x1, image.width - 1))
    # Pillow works in RGB, so fill with red (220, 38, 38) to match the red BGR box.
    draw.rectangle([box_left, box_top, max(box_left + 1, box_right), max(box_top + 1, box_bottom)], fill=(220, 38, 38))
    draw.text((box_left + pad, box_top + pad - bounds[1]), label, font=font, fill=(255, 255, 255))
    return cv2.cvtColor(np.array(image), cv2.COLOR_RGB2BGR)


def render_violation_evidence_from_frame(
    frame,
    event_id: str,
    timestamp_ms: int,
    track_id: int,
    bbox_xyxy: List[int],
    rule_type: str = "violation",
    reference_size=None,
) -> Tuple[str, str]:
    """Write the panoramic full-frame and enlarged vehicle crop for one event.

    Shared by MP4 analysis and live camera so both produce the same evidence:
    red box + Vietnamese label on the full frame, plus a 25px-padded crop.
    """
    evidence_dir = settings.MEDIA_ROOT / "evidence"
    evidence_dir.mkdir(parents=True, exist_ok=True)

    full_filename = f"{event_id}_full.jpg"
    crop_filename = f"{event_id}_crop.jpg"
    full_file_path = evidence_dir / full_filename
    crop_file_path = evidence_dir / crop_filename

    if full_file_path.is_file() and crop_file_path.is_file():
        return (f"/media/evidence/{full_filename}", f"/media/evidence/{crop_filename}")

    if frame is None or getattr(frame, "size", 0) == 0:
        return ("", "")

    height, width = frame.shape[:2]
    x1, y1, x2, y2 = _clamp_box(
        _scale_bbox_to_frame(bbox_xyxy, reference_size, width, height), width, height,
    )

    box_frame = frame.copy()
    cv2.rectangle(box_frame, (x1, y1), (x2, y2), (0, 0, 255), 3)

    # Extract crop from box_frame so the wide full-frame banner never gets chopped off mid-text.
    margin = 25
    cx1 = max(0, x1 - margin)
    cy1 = max(0, y1 - margin)
    cx2 = min(width, x2 + margin)
    cy2 = min(height, y2 + margin)
    crop_img = box_frame[cy1:cy2, cx1:cx2]
    if crop_img.size == 0:
        crop_img = box_frame[y1:y2, x1:x2]
    crop_ok = _write_jpeg(crop_file_path, crop_img)

    full_frame = box_frame.copy()
    label = f"ID:{track_id} · {violation_rule_label(rule_type)} @ {timestamp_ms / 1000:.1f}s"
    ascii_label = f"ID:{track_id} - {ASCII_RULE_LABELS.get(rule_type, 'Vuot Den Do')} @ {timestamp_ms / 1000:.1f}s"
    full_frame = _draw_label_pillow(full_frame, x1, y1, label, ascii_label=ascii_label)
    full_ok = _write_jpeg(full_file_path, full_frame)

    return (
        f"/media/evidence/{full_filename}" if full_ok else "",
        f"/media/evidence/{crop_filename}" if crop_ok else "",
    )


def create_violation_evidence(
    video_path: str | Path,
    event_id: str,
    timestamp_ms: int,
    track_id: int,
    bbox_xyxy: List[int],
    rule_type: str = "violation",
    reference_size=None,
) -> Tuple[str, str]:
    """Capture a video frame and render full + crop evidence images."""
    evidence_dir = settings.MEDIA_ROOT / "evidence"
    full_file_path = evidence_dir / f"{event_id}_full.jpg"
    crop_file_path = evidence_dir / f"{event_id}_crop.jpg"
    if full_file_path.is_file() and crop_file_path.is_file():
        return (f"/media/evidence/{full_file_path.name}", f"/media/evidence/{crop_file_path.name}")

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return ("", "")

    cap.set(cv2.CAP_PROP_POS_MSEC, max(0, timestamp_ms))
    ret, frame = cap.read()
    cap.release()

    if not ret or frame is None:
        return ("", "")

    return render_violation_evidence_from_frame(
        frame=frame,
        event_id=event_id,
        timestamp_ms=timestamp_ms,
        track_id=track_id,
        bbox_xyxy=bbox_xyxy,
        rule_type=rule_type,
        reference_size=reference_size,
    )
