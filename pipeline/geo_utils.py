"""Canonical geometry and projection utilities for The Missing 50 Metres (Toronto).

Pure Python stdlib + numpy only (no shapely, geopandas, scipy, or pyproj).
"""
from __future__ import annotations

import math
from typing import Iterable, List, Sequence, Tuple

# Canonical local equirectangular tangent plane centered on Toronto.
LAT0 = 43.7000
LON0 = -79.4000
M_PER_DEG_LAT = 111132.0
M_PER_DEG_LON = 111320.0 * math.cos(math.radians(LAT0))  # 80480.70268265312 m/deg
WALK_SPEED_MPS = 1.25  # 4.5 km/h (75 m/min -> 750 m = 10-minute walk)
WALK_M_PER_MIN = WALK_SPEED_MPS * 60.0

# Toronto study bounds and generous download sanity bounds.
STUDY_LAT_MIN = 43.575
STUDY_LAT_MAX = 43.865
STUDY_LON_MIN = -79.645
STUDY_LON_MAX = -79.110

SANITY_LAT_MIN = 43.55
SANITY_LAT_MAX = 43.89
SANITY_LON_MIN = -79.68
SANITY_LON_MAX = -79.08

TILE_SIZE_M = 500.0


def ll_to_xy(lat: float, lon: float) -> Tuple[float, float]:
    """Convert WGS84 (lat, lon) to local Toronto metres (x, y)."""
    return ((lon - LON0) * M_PER_DEG_LON, (lat - LAT0) * M_PER_DEG_LAT)


def xy_to_ll(x: float, y: float) -> Tuple[float, float]:
    """Convert local Toronto metres (x, y) to WGS84 (lat, lon)."""
    return (LAT0 + y / M_PER_DEG_LAT, LON0 + x / M_PER_DEG_LON)


def in_sanity_bounds(lat: float, lon: float) -> bool:
    return (SANITY_LAT_MIN <= lat <= SANITY_LAT_MAX) and (SANITY_LON_MIN <= lon <= SANITY_LON_MAX)


def in_study_bounds(lat: float, lon: float) -> bool:
    return (STUDY_LAT_MIN <= lat <= STUDY_LAT_MAX) and (STUDY_LON_MIN <= lon <= STUDY_LON_MAX)


def coord_to_xy(coord: Sequence[float]) -> Tuple[float, float]:
    """Convert GeoJSON [lon, lat, ...] to local (x, y)."""
    return ((coord[0] - LON0) * M_PER_DEG_LON, (coord[1] - LAT0) * M_PER_DEG_LAT)


def ring_to_xy(ring: Sequence[Sequence[float]], decimals: int = 1) -> List[List[float]]:
    out: List[List[float]] = []
    for c in ring:
        x = round((c[0] - LON0) * M_PER_DEG_LON, decimals)
        y = round((c[1] - LAT0) * M_PER_DEG_LAT, decimals)
        if not out or out[-1][0] != x or out[-1][1] != y:
            out.append([x, y])
    return out


def polyline_length(pts: Sequence[Sequence[float]]) -> float:
    total = 0.0
    for i in range(1, len(pts)):
        dx = pts[i][0] - pts[i - 1][0]
        dy = pts[i][1] - pts[i - 1][1]
        total += math.hypot(dx, dy)
    return total


def bbox_of_pts(pts: Sequence[Sequence[float]]) -> Tuple[float, float, float, float]:
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def bbox_intersects(
    a: Tuple[float, float, float, float],
    b: Tuple[float, float, float, float],
    pad: float = 0.0,
) -> bool:
    return not (
        a[2] + pad < b[0]
        or b[2] + pad < a[0]
        or a[3] + pad < b[1]
        or b[3] + pad < a[1]
    )


def tile_coords(x: float, y: float, tile_size: float = TILE_SIZE_M) -> Tuple[int, int]:
    return (math.floor(x / tile_size), math.floor(y / tile_size))


def tile_range_for_bbox(
    bbox: Tuple[float, float, float, float],
    tile_size: float = TILE_SIZE_M,
) -> Tuple[int, int, int, int]:
    tx0 = math.floor(bbox[0] / tile_size)
    ty0 = math.floor(bbox[1] / tile_size)
    tx1 = math.floor(bbox[2] / tile_size)
    ty1 = math.floor(bbox[3] / tile_size)
    return (tx0, ty0, tx1, ty1)


def _orient(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> float:
    return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)


def _on_segment(ax: float, ay: float, bx: float, by: float, px: float, py: float, eps: float = 1e-9) -> bool:
    return (
        min(ax, bx) - eps <= px <= max(ax, bx) + eps
        and min(ay, by) - eps <= py <= max(ay, by) + eps
    )


def segments_intersect(
    ax: float, ay: float, bx: float, by: float,
    cx: float, cy: float, dx: float, dy: float,
) -> bool:
    """Return True if closed segments AB and CD intersect."""
    # Quick bbox reject
    if (max(ax, bx) < min(cx, dx) or max(cx, dx) < min(ax, bx)
            or max(ay, by) < min(cy, dy) or max(cy, dy) < min(ay, by)):
        return False
    o1 = _orient(ax, ay, bx, by, cx, cy)
    o2 = _orient(ax, ay, bx, by, dx, dy)
    o3 = _orient(cx, cy, dx, dy, ax, ay)
    o4 = _orient(cx, cy, dx, dy, bx, by)
    if (o1 > 0 and o2 < 0 or o1 < 0 and o2 > 0) and (o3 > 0 and o4 < 0 or o3 < 0 and o4 > 0):
        return True
    eps = 1e-9
    if abs(o1) <= eps and _on_segment(ax, ay, bx, by, cx, cy, eps):
        return True
    if abs(o2) <= eps and _on_segment(ax, ay, bx, by, dx, dy, eps):
        return True
    if abs(o3) <= eps and _on_segment(cx, cy, dx, dy, ax, ay, eps):
        return True
    if abs(o4) <= eps and _on_segment(cx, cy, dx, dy, bx, by, eps):
        return True
    return False


def point_to_segment_dist(
    px: float, py: float, ax: float, ay: float, bx: float, by: float
) -> float:
    dx = bx - ax
    dy = by - ay
    l2 = dx * dx + dy * dy
    if l2 <= 1e-12:
        return math.hypot(px - ax, py - ay)
    t = ((px - ax) * dx + (py - ay) * dy) / l2
    if t < 0.0:
        t = 0.0
    elif t > 1.0:
        t = 1.0
    proj_x = ax + t * dx
    proj_y = ay + t * dy
    return math.hypot(px - proj_x, py - proj_y)


def segment_to_segment_dist(
    ax: float, ay: float, bx: float, by: float,
    cx: float, cy: float, dx: float, dy: float,
) -> float:
    if segments_intersect(ax, ay, bx, by, cx, cy, dx, dy):
        return 0.0
    return min(
        point_to_segment_dist(ax, ay, cx, cy, dx, dy),
        point_to_segment_dist(bx, by, cx, cy, dx, dy),
        point_to_segment_dist(cx, cy, ax, ay, bx, by),
        point_to_segment_dist(dx, dy, ax, ay, bx, by),
    )


def point_in_ring(px: float, py: float, ring: Sequence[Sequence[float]]) -> bool:
    """Ray-casting point-in-polygon check."""
    inside = False
    n = len(ring)
    if n < 3:
        return False
    j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if ((yi > py) != (yj > py)):
            x_int = (xj - xi) * (py - yi) / (yj - yi + 1e-18) + xi
            if px < x_int:
                inside = not inside
        j = i
    return inside


def shrink_ring(ring: Sequence[Sequence[float]], margin_m: float = 0.5) -> List[Tuple[float, float]]:
    """Shrink polygon ring slightly toward its centroid to tolerate endpoint touches."""
    n = len(ring)
    if n < 3:
        return [(p[0], p[1]) for p in ring]
    pts = ring[:-1] if (ring[0][0] == ring[-1][0] and ring[0][1] == ring[-1][1] and n > 3) else ring
    m = len(pts)
    if m < 3:
        return [(p[0], p[1]) for p in ring]
    cx = sum(p[0] for p in pts) / m
    cy = sum(p[1] for p in pts) / m
    out: List[Tuple[float, float]] = []
    for p in pts:
        dx = p[0] - cx
        dy = p[1] - cy
        d = math.hypot(dx, dy)
        if d <= margin_m * 1.1:
            out.append((cx, cy))
        else:
            s = (d - margin_m) / d
            out.append((cx + dx * s, cy + dy * s))
    out.append(out[0])
    return out


def segment_intersects_ring(
    ax: float, ay: float, bx: float, by: float,
    ring: Sequence[Sequence[float]],
    check_inside: bool = True,
) -> bool:
    n = len(ring)
    if n < 3:
        return False
    for i in range(n - 1):
        if segments_intersect(ax, ay, bx, by, ring[i][0], ring[i][1], ring[i + 1][0], ring[i + 1][1]):
            return True
    if check_inside:
        mx = 0.5 * (ax + bx)
        my = 0.5 * (ay + by)
        if point_in_ring(mx, my, ring):
            return True
    return False


def dp_simplify(pts: Sequence[Sequence[float]], tol: float) -> List[List[float]]:
    """Iterative Ramer-Douglas-Peucker polyline simplification."""
    n = len(pts)
    if n <= 2 or tol <= 0.0:
        return [[round(p[0], 1), round(p[1], 1)] for p in pts]
    keep = [False] * n
    keep[0] = True
    keep[n - 1] = True
    stack = [(0, n - 1)]
    while stack:
        s, e = stack.pop()
        if e - s <= 1:
            continue
        ax, ay = pts[s][0], pts[s][1]
        bx, by = pts[e][0], pts[e][1]
        max_d = -1.0
        idx = -1
        for i in range(s + 1, e):
            d = point_to_segment_dist(pts[i][0], pts[i][1], ax, ay, bx, by)
            if d > max_d:
                max_d = d
                idx = i
        if max_d > tol and idx != -1:
            keep[idx] = True
            stack.append((s, idx))
            stack.append((idx, e))
    return [[round(pts[i][0], 1), round(pts[i][1], 1)] for i in range(n) if keep[i]]


def dp_simplify_ring(ring: Sequence[Sequence[float]], tol: float) -> List[List[float]]:
    if len(ring) <= 4:
        return [[round(p[0], 1), round(p[1], 1)] for p in ring]
    closed = (ring[0][0] == ring[-1][0] and ring[0][1] == ring[-1][1])
    if closed:
        pts = ring[:-1]
    else:
        pts = list(ring)
    if len(pts) <= 4:
        out = [[round(p[0], 1), round(p[1], 1)] for p in pts]
        out.append(out[0])
        return out
    # Split at farthest point from pts[0] so closed ring simplifies cleanly.
    p0 = pts[0]
    far_idx = max(range(1, len(pts)), key=lambda i: (pts[i][0] - p0[0]) ** 2 + (pts[i][1] - p0[1]) ** 2)
    h1 = dp_simplify(pts[: far_idx + 1], tol)
    h2 = dp_simplify(pts[far_idx:] + [p0], tol)
    out = h1[:-1] + h2
    if len(out) < 4:
        out = [[round(p[0], 1), round(p[1], 1)] for p in pts[:3]]
        out.append(out[0])
    elif out[0] != out[-1]:
        out.append(out[0])
    return out


def convex_hull(pts: Sequence[Tuple[float, float]]) -> List[List[float]]:
    """Andrew's monotone chain convex hull."""
    uniq = sorted(set((round(p[0], 1), round(p[1], 1)) for p in pts))
    if len(uniq) <= 2:
        return [[p[0], p[1]] for p in uniq]

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower = []
    for p in uniq:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper = []
    for p in reversed(uniq):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    hull = lower[:-1] + upper[:-1]
    out = [[p[0], p[1]] for p in hull]
    if out:
        out.append(out[0])
    return out


def build_walkshed_polygon(
    center_x: float,
    center_y: float,
    pts_xy: Sequence[Tuple[float, float]],
    n_sectors: int = 72,
    pad_m: float = 28.0,
) -> List[List[float]]:
    """Build a smooth, non-convex polar walk-area polygon around reached nodes."""
    if not pts_xy:
        return []
    if len(pts_xy) < 5:
        ring = []
        for i in range(16):
            ang = 2.0 * math.pi * i / 16
            ring.append([round(center_x + pad_m * math.cos(ang), 1), round(center_y + pad_m * math.sin(ang), 1)])
        ring.append(ring[0])
        return ring

    max_r = [0.0] * n_sectors
    for x, y in pts_xy:
        dx = x - center_x
        dy = y - center_y
        r = math.hypot(dx, dy)
        if r < 1e-3:
            continue
        ang = math.atan2(dy, dx)
        if ang < 0:
            ang += 2.0 * math.pi
        idx = int(ang / (2.0 * math.pi) * n_sectors) % n_sectors
        if r > max_r[idx]:
            max_r[idx] = r

    # Interpolate empty sectors briefly from neighbors so thin corridors don't drop to zero.
    filled = list(max_r)
    for i in range(n_sectors):
        if filled[i] <= 0.0:
            l_val = filled[(i - 1) % n_sectors]
            r_val = filled[(i + 1) % n_sectors]
            if l_val > 0 and r_val > 0:
                filled[i] = 0.5 * (l_val + r_val)
            else:
                filled[i] = max(l_val, r_val) * 0.65

    # One light smoothing pass to avoid jagged spikes.
    smooth = []
    for i in range(n_sectors):
        v = (
            0.2 * filled[(i - 1) % n_sectors]
            + 0.6 * filled[i]
            + 0.2 * filled[(i + 1) % n_sectors]
        )
        if v > 0.0:
            v += pad_m
        smooth.append(v)

    ring: List[List[float]] = []
    for i in range(n_sectors):
        ang = (i + 0.5) * (2.0 * math.pi / n_sectors)
        r = smooth[i]
        if r < pad_m * 0.8:
            r = pad_m * 0.8
        ring.append([round(center_x + r * math.cos(ang), 1), round(center_y + r * math.sin(ang), 1)])
    ring.append(ring[0])
    return ring


def iter_geojson_lines(geom: dict) -> Iterable[List[Sequence[float]]]:
    if not geom:
        return
    gtype = geom.get("type")
    coords = geom.get("coordinates")
    if not coords:
        return
    if gtype == "LineString":
        yield coords
    elif gtype == "MultiLineString":
        for line in coords:
            if line:
                yield line


def iter_geojson_polygons(geom: dict) -> Iterable[List[List[Sequence[float]]]]:
    if not geom:
        return
    gtype = geom.get("type")
    coords = geom.get("coordinates")
    if not coords:
        return
    if gtype == "Polygon":
        yield coords
    elif gtype == "MultiPolygon":
        for poly in coords:
            if poly:
                yield poly


def iter_geojson_points(geom: dict) -> Iterable[Sequence[float]]:
    if not geom:
        return
    gtype = geom.get("type")
    coords = geom.get("coordinates")
    if not coords:
        return
    if gtype == "Point":
        yield coords
    elif gtype == "MultiPoint":
        for pt in coords:
            if pt:
                yield pt
