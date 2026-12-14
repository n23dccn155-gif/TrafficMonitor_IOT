"""Color-agnostic 4-corner tabletop road convention detector (Bird's-Eye View).

Given 4 outer corners of a tabletop 4-way intersection in camera coordinates:
1. Orders corners canonically as [TL, TR, BR, BL] and rectifies to a square Bird's-Eye View.
2. Self-calibrates corner/sidewalk color (CIE-Lab, rejecting 1 outlier corner such as a breadboard)
   and central road color without hardcoding green/white/yellow hues.
3. Separates Road A (vertical) and Road B (horizontal) via corner-exclusion projection across
   opposing arms refined by directional Sobel edge peaks.
4. Locates thin lane markings (centerlines & 4 approach stop lines) via directional Top-Hat
   on Lab deviation from road color, falling back cleanly to road midlines / intersection edges.
5. Projects all 8 geometries back to original camera pixels while strictly preserving
   ``SceneGeometry.deriveScene`` invariants.
"""
from __future__ import annotations

import math
import time

import cv2
import numpy as np


def _polygon_area(pts: np.ndarray) -> float:
    x = pts[:, 0]
    y = pts[:, 1]
    return float(0.5 * abs(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1))))


def order_quad_corners(corners_xy) -> np.ndarray:
    """Validate and canonically order 4 outer corners as [TL, TR, BR, BL]."""
    if not isinstance(corners_xy, (list, tuple, np.ndarray)) or len(corners_xy) != 4:
        raise ValueError("Cần chọn đúng 4 góc ngoài cùng của tấm sa bàn.")
    parsed = []
    for pt in corners_xy:
        if not isinstance(pt, (list, tuple, np.ndarray)) or len(pt) < 2:
            raise ValueError("Tọa độ góc không hợp lệ.")
        x, y = float(pt[0]), float(pt[1])
        if not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError("Tọa độ góc phải là số hữu hạn.")
        parsed.append([x, y])

    arr = np.array(parsed, dtype=np.float32)
    # Check distinct points & minimum spread
    for i in range(4):
        for j in range(i + 1, 4):
            if float(np.hypot(arr[i, 0] - arr[j, 0], arr[i, 1] - arr[j, 1])) < 16.0:
                raise ValueError("4 góc sa bàn quá gần nhau hoặc bị trùng. Hãy chọn lại 4 góc rộng hơn.")

    # Sort counter-clockwise around centroid (in image coordinates y-down -> clockwise visually)
    center = arr.mean(axis=0)
    angles = np.arctan2(arr[:, 1] - center[1], arr[:, 0] - center[0])
    ring = arr[np.argsort(angles)]

    # Verify convexity (cross product of consecutive edges must all share sign)
    crosses = []
    for i in range(4):
        a, b, c = ring[i], ring[(i + 1) % 4], ring[(i + 2) % 4]
        crosses.append((b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0]))
    if not (all(v > 1.0 for v in crosses) or all(v < -1.0 for v in crosses)):
        raise ValueError("4 điểm vừa chọn không tạo thành tứ giác lồi hợp lệ. Hãy chọn 4 góc ngoài sa bàn.")

    if _polygon_area(ring) < 2500.0:
        raise ValueError("Vùng 4 góc sa bàn quá nhỏ để nhận diện đường.")

    # Rotate ring so index 0 is Top-Left (smallest x+y), then ensure TL -> TR -> BR -> BL
    tl_idx = int(np.argmin(ring[:, 0] + ring[:, 1]))
    ordered = np.roll(ring, -tl_idx, axis=0)
    # In y-down image coords, TL->TR->BR->BL has positive signed cross product at TL:
    # (TR - TL) x (BL - TL) > 0
    v_tr = ordered[1] - ordered[0]
    v_bl = ordered[3] - ordered[0]
    if (v_tr[0] * v_bl[1] - v_tr[1] * v_bl[0]) < 0:
        ordered = np.array([ordered[0], ordered[3], ordered[2], ordered[1]], dtype=np.float32)
    return ordered.astype(np.float32)


def _project_points(pts_warped: list[tuple[float, float]], h_inv: np.ndarray, width: int, height: int) -> list[list[int]]:
    arr = np.array(pts_warped, dtype=np.float32).reshape(-1, 1, 2)
    mapped = cv2.perspectiveTransform(arr, h_inv).reshape(-1, 2)
    out: list[list[int]] = []
    for x, y in mapped:
        cx = max(0, min(width - 1, int(round(float(x)))))
        cy = max(0, min(height - 1, int(round(float(y)))))
        out.append([cx, cy])
    return out


def detect_tabletop_roads_from_corners(frame_bgr: np.ndarray, corners_xy, warp_size: int = 600) -> dict:
    """Detect all 8 tabletop road conventions from 4 outer tabletop corners without color assumptions."""
    if frame_bgr is None or getattr(frame_bgr, "size", 0) == 0:
        raise ValueError("Không có khung hình hợp lệ để nhận diện đường.")
    fh, fw = frame_bgr.shape[:2]
    if fw < 64 or fh < 64:
        raise ValueError("Khung hình quá nhỏ để nhận diện quy ước đường.")

    t0 = time.perf_counter()
    S = max(300, int(warp_size))
    src_quad = order_quad_corners(corners_xy)
    dst_quad = np.array([[0, 0], [S - 1, 0], [S - 1, S - 1], [0, S - 1]], dtype=np.float32)
    H = cv2.getPerspectiveTransform(src_quad, dst_quad)
    H_inv = np.linalg.inv(H)

    warped = cv2.warpPerspective(frame_bgr, H, (S, S), flags=cv2.INTER_LINEAR)
    lab = cv2.cvtColor(warped, cv2.COLOR_BGR2LAB).astype(np.float32)
    gray = cv2.cvtColor(warped, cv2.COLOR_BGR2GRAY).astype(np.float32)

    # 1. Self-calibrate corner/sidewalk color from 4 corner patches, auto-dropping 1 outlier (e.g. breadboard)
    m1, m2 = int(0.05 * S), int(0.22 * S)
    patches = [
        lab[m1:m2, m1:m2],
        lab[m1:m2, S - m2:S - m1],
        lab[S - m2:S - m1, S - m2:S - m1],
        lab[S - m2:S - m1, m1:m2],
    ]
    c_meds = [np.median(p.reshape(-1, 3), axis=0) for p in patches]
    pair_dists = [
        sorted([float(np.linalg.norm(c_meds[i] - c_meds[j])) for j in range(4) if j != i])
        for i in range(4)
    ]
    outlier_corner = int(np.argmax([d[0] + d[1] for d in pair_dists]))
    inlier_px = np.vstack([patches[i].reshape(-1, 3) for i in range(4) if i != outlier_corner])
    c_corner = np.median(inlier_px, axis=0)
    corner_spread = float(np.percentile(np.linalg.norm(inlier_px - c_corner, axis=1), 92))

    # 2. Self-calibrate road surface color from central intersection patch
    c1, c2 = int(0.42 * S), int(0.58 * S)
    c_road = np.median(lab[c1:c2, c1:c2].reshape(-1, 3), axis=0)
    road_corner_sep = float(np.linalg.norm(c_road - c_corner))

    # 3. Color-agnostic corner exclusion mask + dual-arm consensus + directional Sobel edge refinement
    d_corner = np.linalg.norm(lab - c_corner, axis=2)
    d_road = np.linalg.norm(lab - c_road, axis=2)
    corner_thresh = min(max(18.0, corner_spread * 1.45), max(18.0, road_corner_sep * 0.52))
    is_corner = (d_corner <= corner_thresh).astype(np.float32)

    arm1_a, arm1_b = int(0.05 * S), int(0.26 * S)
    arm2_a, arm2_b = int(0.74 * S), int(0.95 * S)

    # Taking MAX corner occupancy across opposing arms ignores breadboard/objects sitting in one corner
    cA_top = is_corner[arm1_a:arm1_b, :].mean(axis=0)
    cA_bot = is_corner[arm2_a:arm2_b, :].mean(axis=0)
    prof_A = 1.0 - np.maximum(cA_top, cA_bot)

    cB_left = is_corner[:, arm1_a:arm1_b].mean(axis=1)
    cB_right = is_corner[:, arm2_a:arm2_b].mean(axis=1)
    prof_B = 1.0 - np.maximum(cB_left, cB_right)

    gx = np.abs(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3))
    gy = np.abs(cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3))
    edge_A = 0.5 * (gx[arm1_a:arm1_b, :].mean(axis=0) + gx[arm2_a:arm2_b, :].mean(axis=0))
    edge_B = 0.5 * (gy[:, arm1_a:arm1_b].mean(axis=1) + gy[:, arm2_a:arm2_b].mean(axis=1))

    def _find_road_bounds(prof: np.ndarray, edge_prof: np.ndarray) -> tuple[int, int]:
        lo_lim, hi_lim = int(0.15 * S), int(0.85 * S)
        above = prof[lo_lim:hi_lim] >= 0.50
        best_l, best_r, cur_l, best_len = int(0.35 * S), int(0.65 * S), None, 0
        for idx, flag in enumerate(above):
            if flag and cur_l is None:
                cur_l = lo_lim + idx
            elif not flag and cur_l is not None:
                cur_r = lo_lim + idx - 1
                if cur_r - cur_l > best_len:
                    best_len, best_l, best_r = cur_r - cur_l, cur_l, cur_r
                cur_l = None
        if cur_l is not None:
            cur_r = hi_lim - 1
            if cur_r - cur_l > best_len:
                best_len, best_l, best_r = cur_r - cur_l, cur_l, cur_r
        # Sanity bounds if road contrast was near-zero
        if best_len < int(0.12 * S) or best_len > int(0.65 * S):
            best_l, best_r = int(0.35 * S), int(0.65 * S)

        def _snap_edge(pos: int) -> int:
            a, b = max(int(0.10 * S), pos - 14), min(int(0.90 * S), pos + 14)
            sub = edge_prof[a:b + 1]
            if sub.size and float(sub.max()) > 12.0:
                return int(a + np.argmax(sub))
            return pos

        left = _snap_edge(best_l)
        right = _snap_edge(best_r)
        if right - left < int(0.12 * S):
            return int(0.35 * S), int(0.65 * S)
        return left, right

    xL, xR = _find_road_bounds(prof_A, edge_A)
    yT, yB = _find_road_bounds(prof_B, edge_B)

    # 4. Color-agnostic thin-line Top-Hat detector for centerlines and 4 approach stop lines
    dev = np.clip(d_road, 0, 120).astype(np.float32)
    thin_k = max(13, int(round(S * 0.032)) | 1)  # ~19px at 600x600: suppresses cars, keeps thin markings
    k_thin_v = cv2.getStructuringElement(cv2.MORPH_RECT, (thin_k, 1))
    k_thin_h = cv2.getStructuringElement(cv2.MORPH_RECT, (1, thin_k))
    thin_v = np.maximum(0.0, dev - cv2.morphologyEx(dev, cv2.MORPH_OPEN, k_thin_v))
    thin_h = np.maximum(0.0, dev - cv2.morphologyEx(dev, cv2.MORPH_OPEN, k_thin_h))

    def _find_centerline(thin_map: np.ndarray, r_lo: int, r_hi: int, inter_lo: int, inter_hi: int,
                         axis_vertical: bool) -> tuple[int, bool]:
        w = r_hi - r_lo
        s_lo, s_hi = int(r_lo + 0.35 * w), int(r_hi - 0.35 * w)
        if s_hi <= s_lo:
            return int(round((r_lo + r_hi) / 2.0)), False
        margin_arm = int(0.04 * S)
        if axis_vertical:
            b1 = thin_map[margin_arm:max(margin_arm + 1, inter_lo - 10), s_lo:s_hi]
            b2 = thin_map[min(S - margin_arm - 1, inter_hi + 10):S - margin_arm, s_lo:s_hi]
            score = np.concatenate([b1, b2], axis=0).mean(axis=0) if (b1.size + b2.size) > 0 else np.array([])
        else:
            b1 = thin_map[s_lo:s_hi, margin_arm:max(margin_arm + 1, inter_lo - 10)]
            b2 = thin_map[s_lo:s_hi, min(S - margin_arm - 1, inter_hi + 10):S - margin_arm]
            score = np.concatenate([b1, b2], axis=1).mean(axis=1) if (b1.size + b2.size) > 0 else np.array([])
        if score.size and float(score.max()) >= max(6.0, float(np.median(score)) * 1.8):
            return int(s_lo + np.argmax(score)), True
        return int(round((r_lo + r_hi) / 2.0)), False

    cxA, found_cA = _find_centerline(thin_v, xL, xR, yT, yB, axis_vertical=True)
    cyB, found_cB = _find_centerline(thin_h, yT, yB, xL, xR, axis_vertical=False)

    def _find_stop_pos(thin_map: np.ndarray, edge_pos: int, lane_lo: int, lane_hi: int,
                       search_out_sign: int, is_horizontal_line: bool) -> tuple[int, bool]:
        l_pad = max(4, int(0.14 * (lane_hi - lane_lo)))
        a_lo = lane_lo + l_pad
        a_hi = max(a_lo + 2, lane_hi - l_pad)
        p1 = edge_pos - search_out_sign * 10
        p2 = edge_pos + search_out_sign * 34
        lo, hi = max(6, min(p1, p2)), min(S - 7, max(p1, p2))
        band = thin_map[lo:hi + 1, a_lo:a_hi] if is_horizontal_line else thin_map[a_lo:a_hi, lo:hi + 1]
        score = band.mean(axis=1 if is_horizontal_line else 0) if band.size else np.array([])
        if score.size and float(score.max()) >= max(8.0, float(np.median(score)) * 1.9):
            return int(lo + np.argmax(score)), True
        return int(edge_pos), False

    # Vietnam right-hand traffic layout:
    # A1 (left half, top -> down), A2 (right half, bottom -> up)
    # B1 (bottom half, left -> right), B2 (top half, right -> left)
    yStopA1, found_sA1 = _find_stop_pos(thin_h, yT, xL, cxA, -1, True)
    yStopA2, found_sA2 = _find_stop_pos(thin_h, yB, cxA, xR, +1, True)
    xStopB1, found_sB1 = _find_stop_pos(thin_v, xL, cyB, yB, -1, False)
    xStopB2, found_sB2 = _find_stop_pos(thin_v, xR, yT, cyB, +1, False)

    # Guarantee strict ordering around center (cxA, cyB) so SceneGeometry.deriveScene(strict=True) always succeeds
    min_gap = max(12, int(0.04 * S))
    if yStopA1 >= cyB - min_gap:
        yStopA1 = max(6, min(yT, cyB - min_gap))
        found_sA1 = False
    if yStopA2 <= cyB + min_gap:
        yStopA2 = min(S - 7, max(yB, cyB + min_gap))
        found_sA2 = False
    if xStopB1 >= cxA - min_gap:
        xStopB1 = max(6, min(xL, cxA - min_gap))
        found_sB1 = False
    if xStopB2 <= cxA + min_gap:
        xStopB2 = min(S - 7, max(xR, cxA + min_gap))
        found_sB2 = False

    # 5. Build canonical 8 geometries in Bird's-Eye space (with safe interior insets) and project back to camera frame
    axis_inset = max(8.0, 0.02 * S)
    pad_a1 = max(4.0, 0.08 * max(10, cxA - xL))
    pad_a2 = max(4.0, 0.08 * max(10, xR - cxA))
    pad_b1 = max(4.0, 0.08 * max(10, yB - cyB))
    pad_b2 = max(4.0, 0.08 * max(10, cyB - yT))

    road_A_poly = _project_points([(xL, 0), (xR, 0), (xR, S - 1), (xL, S - 1)], H_inv, fw, fh)
    boundary_A = _project_points([(cxA, axis_inset), (cxA, S - 1 - axis_inset)], H_inv, fw, fh)
    stop_A1 = _project_points([(xL + pad_a1, yStopA1), (cxA - pad_a1, yStopA1)], H_inv, fw, fh)
    stop_A2 = _project_points([(cxA + pad_a2, yStopA2), (xR - pad_a2, yStopA2)], H_inv, fw, fh)

    road_B_poly = _project_points([(0, yT), (S - 1, yT), (S - 1, yB), (0, yB)], H_inv, fw, fh)
    boundary_B = _project_points([(axis_inset, cyB), (S - 1 - axis_inset, cyB)], H_inv, fw, fh)
    stop_B1 = _project_points([(xStopB1, cyB + pad_b1), (xStopB1, yB - pad_b1)], H_inv, fw, fh)
    stop_B2 = _project_points([(xStopB2, yT + pad_b2), (xStopB2, cyB - pad_b2)], H_inv, fw, fh)

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    return {
        "scene": {
            "reference_size": [int(fw), int(fh)],
            "roads": {
                "A": {
                    "name": "Đường A",
                    "signal_group": "A",
                    "road_polygon": road_A_poly,
                    "center_boundary": boundary_A,
                    "direction_regions": [
                        {"id": "A1", "name": "Làn A1", "polygon": [], "allowed_direction": [0, 1]},
                        {"id": "A2", "name": "Làn A2", "polygon": [], "allowed_direction": [0, -1]},
                    ],
                    "stop_lines": [
                        {"id": "stop_A1", "direction_region_id": "A1", "line": stop_A1},
                        {"id": "stop_A2", "direction_region_id": "A2", "line": stop_A2},
                    ],
                },
                "B": {
                    "name": "Đường B",
                    "signal_group": "B",
                    "road_polygon": road_B_poly,
                    "center_boundary": boundary_B,
                    "direction_regions": [
                        {"id": "B1", "name": "Làn B1", "polygon": [], "allowed_direction": [1, 0]},
                        {"id": "B2", "name": "Làn B2", "polygon": [], "allowed_direction": [-1, 0]},
                    ],
                    "stop_lines": [
                        {"id": "stop_B1", "direction_region_id": "B1", "line": stop_B1},
                        {"id": "stop_B2", "direction_region_id": "B2", "line": stop_B2},
                    ],
                },
            },
            "intersection_polygon": [],
        },
        "diagnostics": {
            "elapsed_ms": elapsed_ms,
            "outlier_corner": outlier_corner,
            "road_corner_separation": round(road_corner_sep, 1),
            "detected_centerlines": {"A": found_cA, "B": found_cB},
            "detected_stop_lines": {
                "stop_A1": found_sA1,
                "stop_A2": found_sA2,
                "stop_B1": found_sB1,
                "stop_B2": found_sB2,
            },
        },
    }
