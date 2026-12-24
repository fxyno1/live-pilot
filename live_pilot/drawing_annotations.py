"""
Skydive-style hand-drawn screen annotation geometry builders for Live Pilot.

Generates natural slightly wobbled clockwise stroke paths (ellipse/circle/rect/line/polyline)
mirroring Skydive's observed coral-red hand-drawn highlight circle animation (~0.62s stroke).
Pure geometry — zero OS mouse injection, zero side effects.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

DEFAULT_ANNOTATION_COLOR = "#F0543E"  # Skydive coral-red
DEFAULT_ANNOTATION_WIDTH = 4.0
DEFAULT_ANNOTATION_TTL_S = 7.0
DEFAULT_ANIM_DURATION_S = 0.62


def _stable_noise(seed: float, angle: float) -> float:
    return (
        0.55 * math.sin(angle * 2.0 + seed * 1.3)
        + 0.30 * math.cos(angle * 3.0 - seed * 0.7)
        + 0.15 * math.sin(angle * 5.0 + seed * 2.1)
    )


def build_hand_drawn_ellipse_points(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    *,
    pad: float = 12.0,
    wobble: float = 3.2,
    steps: int = 48,
    overlap: float = 0.08,
    seed: float = 1.7,
) -> List[Tuple[float, float]]:
    """Return clockwise points starting near top-center with slight natural wobble & end overlap."""
    lx, rx = (min(x0, x1) - pad), (max(x0, x1) + pad)
    ty, by = (min(y0, y1) - pad * 0.7), (max(y0, y1) + pad * 0.7)
    cx = (lx + rx) * 0.5
    cy = (ty + by) * 0.5
    # Expand radii so the ellipse cleanly encloses all 4 corners of rectangular text blocks without cutting letters
    rad_x = max(18.0, (rx - lx) * 0.58)
    rad_y = max(16.0, (by - ty) * 0.66)

    total_angle = 2.0 * math.pi * (1.0 + max(0.0, min(0.25, overlap)))
    start_angle = -math.pi * 0.5 - 0.12  # Slightly left of top-center, clockwise
    pts: List[Tuple[float, float]] = []
    n = max(16, int(steps))
    for i in range(n + 1):
        t = i / n
        ang = start_angle + total_angle * t
        nrm = _stable_noise(seed, ang)
        # Subtle overshoot / spiral-in at the closing overlap just like a real red pen!
        end_drift = (t - 1.0) * 3.5 if t > 0.92 else 0.0
        px = cx + (rad_x + wobble * nrm + end_drift) * math.cos(ang)
        py = cy + (rad_y + wobble * 0.72 * nrm - end_drift * 0.5) * math.sin(ang)
        pts.append((round(px, 1), round(py, 1)))
    return pts


def build_hand_drawn_rect_points(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    *,
    pad: float = 8.0,
    wobble: float = 2.0,
    seed: float = 2.3,
) -> List[Tuple[float, float]]:
    lx, rx = min(x0, x1) - pad, max(x0, x1) + pad
    ty, by = min(y0, y1) - pad, max(y0, y1) + pad
    corners = [(lx, ty), (rx, ty), (rx, by), (lx, by), (lx + 6.0, ty + 2.0)]
    pts: List[Tuple[float, float]] = []
    for seg_idx in range(len(corners) - 1):
        ax, ay = corners[seg_idx]
        bx, by_ = corners[seg_idx + 1]
        sub = 8
        for j in range(sub):
            t = j / sub
            ang = (seg_idx * sub + j) * 0.45
            nx = _stable_noise(seed, ang) * wobble
            ny = _stable_noise(seed + 1.9, ang) * wobble
            pts.append((round(ax + (bx - ax) * t + nx, 1), round(ay + (by_ - ay) * t + ny, 1)))
    pts.append((round(corners[-1][0], 1), round(corners[-1][1], 1)))
    return pts


def build_hand_drawn_line_points(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    *,
    wobble: float = 1.6,
    steps: int = 18,
    seed: float = 0.9,
) -> List[Tuple[float, float]]:
    pts: List[Tuple[float, float]] = []
    n = max(4, int(steps))
    for i in range(n + 1):
        t = i / n
        arc = math.sin(t * math.pi)
        ang = t * 4.5
        nx = _stable_noise(seed, ang) * wobble * arc
        ny = _stable_noise(seed + 2.1, ang) * wobble * arc
        pts.append((round(x0 + (x1 - x0) * t + nx, 1), round(y0 + (y1 - y0) * t + ny, 1)))
    return pts


def build_annotation_spec(
    *,
    kind: str = "ellipse",
    bbox: Optional[Sequence[float]] = None,
    points: Optional[Sequence[Sequence[float]]] = None,
    label: str = "",
    color: str = DEFAULT_ANNOTATION_COLOR,
    width: float = DEFAULT_ANNOTATION_WIDTH,
    ttl_s: float = DEFAULT_ANNOTATION_TTL_S,
    anim_dur_s: float = DEFAULT_ANIM_DURATION_S,
) -> Dict[str, Any]:
    k = (kind or "ellipse").strip().lower()
    if k == "circle" and bbox is not None and len(bbox) == 4:
        x0, y0, x1, y1 = [float(v) for v in bbox]
        cx, cy = (x0 + x1) * 0.5, (y0 + y1) * 0.5
        r = max(abs(x1 - x0), abs(y1 - y0)) * 0.5
        stroke_pts = build_hand_drawn_ellipse_points(cx - r, cy - r, cx + r, cy + r)
    elif k in ("ellipse", "circle") and bbox is not None and len(bbox) == 4:
        stroke_pts = build_hand_drawn_ellipse_points(*[float(v) for v in bbox])
    elif k in ("rect", "box") and bbox is not None and len(bbox) == 4:
        stroke_pts = build_hand_drawn_rect_points(*[float(v) for v in bbox])
    elif k == "line" and bbox is not None and len(bbox) == 4:
        stroke_pts = build_hand_drawn_line_points(*[float(v) for v in bbox])
    elif k == "polyline" and points and len(points) >= 2:
        stroke_pts = [(round(float(p[0]), 1), round(float(p[1]), 1)) for p in points if len(p) >= 2]
    elif k == "label" and bbox is not None and len(bbox) >= 2:
        stroke_pts = [(round(float(bbox[0]), 1), round(float(bbox[1]), 1))]
    else:
        stroke_pts = []

    col = str(color or DEFAULT_ANNOTATION_COLOR).strip()
    if not col.startswith("#"):
        col = DEFAULT_ANNOTATION_COLOR
    return {
        "kind": k,
        "points": stroke_pts,
        "bbox": [round(float(v), 1) for v in bbox] if bbox and len(bbox) == 4 else None,
        "label": str(label or "")[:64],
        "color": col,
        "width": max(1.5, min(10.0, float(width or DEFAULT_ANNOTATION_WIDTH))),
        "ttl_s": max(1.0, min(60.0, float(ttl_s or DEFAULT_ANNOTATION_TTL_S))),
        "anim_dur_s": max(0.05, min(2.0, float(anim_dur_s or DEFAULT_ANIM_DURATION_S))),
    }
