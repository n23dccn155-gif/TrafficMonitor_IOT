"""Tests for color-agnostic 4-corner tabletop road convention auto-detection."""
from __future__ import annotations

import base64
import json

import cv2
import numpy as np
import pytest
from django.test import Client

from monitor.services.road_auto_detect_service import (
    detect_tabletop_roads_from_corners,
    order_quad_corners,
)


def _render_synthetic_tabletop(
    corner_bgr,
    road_bgr,
    marking_bgr,
    road_a=(210, 390, 306),
    road_b=(220, 380, 294),
    stops=(210, 390, 200, 400),
    add_breadboard: bool = False,
    with_markings: bool = True,
):
    """Render a perspective-warped 4-way tabletop intersection in any arbitrary color palette."""
    S = 600
    board = np.full((S, S, 3), corner_bgr, dtype=np.uint8)
    xL, xR, cxA = road_a
    yT, yB, cyB = road_b
    yA1, yA2, xB1, xB2 = stops

    board[:, xL:xR] = road_bgr
    board[yT:yB, :] = road_bgr

    if add_breadboard:
        board[430:575, 415:575] = (230, 230, 230)
        board[460:540, 440:540] = (50, 50, 55)

    if with_markings:
        for y in range(20, max(25, yT - 15), 28):
            board[y:y + 15, cxA - 3:cxA + 3] = marking_bgr
        for y in range(min(S - 25, yB + 15), S - 20, 28):
            board[y:y + 15, cxA - 3:cxA + 3] = marking_bgr
        for x in range(20, max(25, xL - 15), 28):
            board[cyB - 3:cyB + 3, x:x + 15] = marking_bgr
        for x in range(min(S - 25, xR + 15), S - 20, 28):
            board[cyB - 3:cyB + 3, x:x + 15] = marking_bgr
        # 4 approach stop lines (Vietnam right-hand traffic)
        board[yA1 - 3:yA1 + 3, xL + 6:cxA - 6] = marking_bgr
        board[yA2 - 3:yA2 + 3, cxA + 6:xR - 6] = marking_bgr
        board[cyB + 6:yB - 6, xB1 - 3:xB1 + 3] = marking_bgr
        board[yT + 6:cyB - 6, xB2 - 3:xB2 + 3] = marking_bgr

    quad = np.array([[160, 60], [640, 75], [740, 540], [70, 520]], dtype=np.float32)
    H = cv2.getPerspectiveTransform(
        np.array([[0, 0], [S - 1, 0], [S - 1, S - 1], [0, S - 1]], dtype=np.float32),
        quad,
    )
    bg = np.full((600, 800, 3), (185, 185, 185), dtype=np.uint8)
    cam = cv2.warpPerspective(board, H, (800, 600), dst=bg, borderMode=cv2.BORDER_TRANSPARENT)
    return cam, quad, H


def _warped_pt(pt_xy, H_inv):
    arr = np.array([[pt_xy]], dtype=np.float32)
    mapped = cv2.perspectiveTransform(arr, H_inv)[0, 0]
    return float(mapped[0]), float(mapped[1])


def test_color_agnostic_gray_black_white_asphalt_theme():
    """Bảng màu nhựa đường đen + vỉa hè xám + vạch trắng (không có xanh lá / vàng) vẫn bắt chuẩn +-5px."""
    cam, quad, H = _render_synthetic_tabletop(
        corner_bgr=(150, 150, 155),
        road_bgr=(35, 35, 38),
        marking_bgr=(245, 245, 245),
        road_a=(210, 390, 306),
        road_b=(220, 380, 294),
        stops=(210, 390, 200, 400),
    )
    res = detect_tabletop_roads_from_corners(cam, quad.tolist())
    H_inv = np.linalg.inv(H)
    rA = res["scene"]["roads"]["A"]
    rB = res["scene"]["roads"]["B"]

    assert res["diagnostics"]["detected_centerlines"] == {"A": True, "B": True}
    assert all(res["diagnostics"]["detected_stop_lines"].values())

    # Map detected road_A / boundary_A / stops back into 600x600 ground-truth space to verify <= 5px error
    ax_l, _ = _warped_pt(rA["road_polygon"][0], H_inv)
    ax_r, _ = _warped_pt(rA["road_polygon"][1], H_inv)
    ac_x, _ = _warped_pt(rA["center_boundary"][0], H_inv)
    _, by_t = _warped_pt(rB["road_polygon"][0], H_inv)
    _, by_b = _warped_pt(rB["road_polygon"][3], H_inv)
    _, bc_y = _warped_pt(rB["center_boundary"][0], H_inv)

    assert abs(ax_l - 210) <= 5 and abs(ax_r - 390) <= 5 and abs(ac_x - 306) <= 4
    assert abs(by_t - 220) <= 5 and abs(by_b - 380) <= 5 and abs(bc_y - 294) <= 4

    _, sA1_y = _warped_pt(rA["stop_lines"][0]["line"][0], H_inv)
    _, sA2_y = _warped_pt(rA["stop_lines"][1]["line"][0], H_inv)
    sB1_x, _ = _warped_pt(rB["stop_lines"][0]["line"][0], H_inv)
    sB2_x, _ = _warped_pt(rB["stop_lines"][1]["line"][0], H_inv)
    assert abs(sA1_y - 210) <= 5 and abs(sA2_y - 390) <= 5
    assert abs(sB1_x - 200) <= 5 and abs(sB2_x - 400) <= 5


def test_color_agnostic_wood_blue_red_with_breadboard_and_arbitrary_click_order():
    """Bảng màu gỗ + đường xanh dương + vạch đỏ + breadboard che góc dưới-phải, click thứ tự bất kỳ."""
    cam, quad, H = _render_synthetic_tabletop(
        corner_bgr=(70, 110, 155),
        road_bgr=(170, 100, 45),
        marking_bgr=(30, 30, 225),
        road_a=(220, 370, 295),
        road_b=(230, 390, 310),
        stops=(225, 395, 215, 375),
        add_breadboard=True,
    )
    # Shuffle click order (BL, TR, TL, BR) -> must canonicalize cleanly and drop breadboard corner (idx 2 = BR)
    shuffled = [quad[3].tolist(), quad[1].tolist(), quad[0].tolist(), quad[2].tolist()]
    res = detect_tabletop_roads_from_corners(cam, shuffled)
    assert res["diagnostics"]["outlier_corner"] == 2
    assert res["diagnostics"]["detected_centerlines"] == {"A": True, "B": True}
    assert all(res["diagnostics"]["detected_stop_lines"].values())

    H_inv = np.linalg.inv(H)
    rA = res["scene"]["roads"]["A"]
    rB = res["scene"]["roads"]["B"]
    ax_l, _ = _warped_pt(rA["road_polygon"][0], H_inv)
    ax_r, _ = _warped_pt(rA["road_polygon"][1], H_inv)
    _, by_t = _warped_pt(rB["road_polygon"][0], H_inv)
    _, by_b = _warped_pt(rB["road_polygon"][3], H_inv)
    assert abs(ax_l - 220) <= 5 and abs(ax_r - 370) <= 5
    assert abs(by_t - 230) <= 5 and abs(by_b - 390) <= 5


def test_fallback_without_lane_markings_still_produces_valid_geometry():
    """Sa bàn không dán băng dính kẻ vạch vẫn chia đúng trục giữa và đặt 4 vạch dừng tại biên ngã tư."""
    cam, quad, _ = _render_synthetic_tabletop(
        corner_bgr=(50, 140, 50),
        road_bgr=(220, 220, 220),
        marking_bgr=(220, 220, 220),
        with_markings=False,
    )
    res = detect_tabletop_roads_from_corners(cam, quad.tolist())
    assert res["diagnostics"]["detected_centerlines"] == {"A": False, "B": False}
    for key in ("A", "B"):
        road = res["scene"]["roads"][key]
        assert len(road["road_polygon"]) == 4
        assert len(road["center_boundary"]) == 2
        assert len(road["stop_lines"]) == 2
        assert all(len(s["line"]) == 2 for s in road["stop_lines"])


def test_order_quad_corners_rejects_degenerate_and_non_convex():
    with pytest.raises(ValueError):
        order_quad_corners([[0, 0], [100, 0], [200, 0]])  # only 3 points
    with pytest.raises(ValueError):
        order_quad_corners([[0, 0], [100, 0], [200, 0], [300, 0]])  # collinear
    with pytest.raises(ValueError):
        order_quad_corners([[10, 10], [20, 10], [20, 20], [10, 20]])  # too tiny


@pytest.mark.django_db
def test_scene_auto_detect_api_end_to_end_and_security():
    client = Client()
    cam, quad, _ = _render_synthetic_tabletop(
        corner_bgr=(150, 150, 155),
        road_bgr=(35, 35, 38),
        marking_bgr=(245, 245, 245),
    )
    ok, buf = cv2.imencode(".jpg", cam)
    assert ok
    data_url = "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode("ascii")

    # 1) Valid local POST with image_data_url
    resp = client.post(
        "/api/scene-configs/auto-detect/",
        data=json.dumps({
            "source_id": "live",
            "reference_size": [800, 600],
            "corners": quad.tolist(),
            "image_data_url": data_url,
        }),
        content_type="application/json",
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["scene"]["reference_size"] == [800, 600]
    assert len(body["scene"]["roads"]["A"]["road_polygon"]) == 4
    assert len(body["scene"]["roads"]["B"]["stop_lines"]) == 2

    # 2) Degenerate corners -> 400
    bad_resp = client.post(
        "/api/scene-configs/auto-detect/",
        data=json.dumps({
            "source_id": "live",
            "corners": [[0, 0], [10, 0], [20, 0], [30, 0]],
            "image_data_url": data_url,
        }),
        content_type="application/json",
    )
    assert bad_resp.status_code == 400

    # 3) Non-local client -> 403
    remote_resp = client.post(
        "/api/scene-configs/auto-detect/",
        data=json.dumps({"corners": quad.tolist(), "image_data_url": data_url}),
        content_type="application/json",
        REMOTE_ADDR="192.168.1.99",
    )
    assert remote_resp.status_code == 403
