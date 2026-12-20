"""In-memory walkable graph engine, local layer index, search, and feasibility checks.

Pure Python 3 stdlib + numpy only (no shapely, geopandas, scipy, or pyproj).
"""
from __future__ import annotations

import heapq
import json
import math
import os
import threading
import time
from collections import OrderedDict, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

# Canonical local equirectangular projection centered on Toronto.
LAT0 = 43.7000
LON0 = -79.4000
M_PER_DEG_LAT = 111132.0
M_PER_DEG_LON = 111320.0 * math.cos(math.radians(LAT0))  # 80480.70268265312 m/deg
WALK_SPEED_MPS = 1.25  # 4.5 km/h (75 m/min -> 750 m = 10-minute walk)

M_PER_MIN = WALK_SPEED_MPS * 60.0  # 75.0
ISOCHRONE_MINUTES = (5, 10, 15)
ISOCHRONE_RADII = {m: m * M_PER_MIN for m in ISOCHRONE_MINUTES}

TILE_SIZE_M = 500.0
SNAP_CELL_M = 50.0
MAX_EVAL_LINKS = 25
DEFAULT_LOCAL_RADIUS_M = 1650.0
DEFAULT_BUILDING_RADIUS_M = 1250.0
DEFAULT_BUILDING_CAP = 4000
MAX_DETOUR_CUTOFF_M = 4500.0
EXPRESSWAY_BUFFER_M = 18.0


def ll_to_xy(lat: float, lon: float) -> Tuple[float, float]:
    """Convert WGS84 (lat, lon) to local Toronto metres (x, y)."""
    x = (lon - LON0) * M_PER_DEG_LON
    y = (lat - LAT0) * M_PER_DEG_LAT
    return x, y


def xy_to_ll(x: float, y: float) -> Tuple[float, float]:
    """Convert local Toronto metres (x, y) to WGS84 (lat, lon)."""
    lat = LAT0 + y / M_PER_DEG_LAT
    lon = LON0 + x / M_PER_DEG_LON
    return lat, lon


def _clamp_finite(value: Any, default: float = 0.0) -> float:
    try:
        v = float(value)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def _tile_key(x: float, y: float, size: float = TILE_SIZE_M) -> Tuple[int, int]:
    return (math.floor(x / size), math.floor(y / size))


def _bbox_of_coords(coords: Sequence[Sequence[float]]) -> Optional[Tuple[float, float, float, float]]:
    if not coords:
        return None
    minx = miny = float("inf")
    maxx = maxy = float("-inf")
    for pt in coords:
        px = pt[0]
        py = pt[1]
        if px < minx:
            minx = px
        if py < miny:
            miny = py
        if px > maxx:
            maxx = px
        if py > maxy:
            maxy = py
    return (minx, miny, maxx, maxy)


def _orient(ax: float, ay: float, bx: float, by: float, cx: float, cy: float) -> float:
    return (bx - ax) * (cy - ay) - (by - ay) * (cx - ax)


def _on_segment(ax: float, ay: float, bx: float, by: float, px: float, py: float) -> bool:
    return min(ax, bx) - 1e-9 <= px <= max(ax, bx) + 1e-9 and min(ay, by) - 1e-9 <= py <= max(ay, by) + 1e-9


def _segments_intersect(
    ax: float, ay: float, bx: float, by: float,
    cx: float, cy: float, dx: float, dy: float,
) -> bool:
    if max(ax, bx) < min(cx, dx) or max(cx, dx) < min(ax, bx):
        return False
    if max(ay, by) < min(cy, dy) or max(cy, dy) < min(ay, by):
        return False
    o1 = _orient(ax, ay, bx, by, cx, cy)
    o2 = _orient(ax, ay, bx, by, dx, dy)
    o3 = _orient(cx, cy, dx, dy, ax, ay)
    o4 = _orient(cx, cy, dx, dy, bx, by)
    if (o1 > 0) != (o2 > 0) and (o3 > 0) != (o4 > 0):
        return True
    if abs(o1) <= 1e-9 and _on_segment(ax, ay, bx, by, cx, cy):
        return True
    if abs(o2) <= 1e-9 and _on_segment(ax, ay, bx, by, dx, dy):
        return True
    if abs(o3) <= 1e-9 and _on_segment(cx, cy, dx, dy, ax, ay):
        return True
    if abs(o4) <= 1e-9 and _on_segment(cx, cy, dx, dy, bx, by):
        return True
    return False


def _point_to_seg_dist(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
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
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _seg_to_seg_dist(
    ax: float, ay: float, bx: float, by: float,
    cx: float, cy: float, dx: float, dy: float,
) -> float:
    if _segments_intersect(ax, ay, bx, by, cx, cy, dx, dy):
        return 0.0
    return min(
        _point_to_seg_dist(ax, ay, cx, cy, dx, dy),
        _point_to_seg_dist(bx, by, cx, cy, dx, dy),
        _point_to_seg_dist(cx, cy, ax, ay, bx, by),
        _point_to_seg_dist(dx, dy, ax, ay, bx, by),
    )


def _point_in_ring(px: float, py: float, ring: Sequence[Sequence[float]]) -> bool:
    n = len(ring)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if ((yi > py) != (yj > py)) and (px < (xj - xi) * (py - yi) / ((yj - yi) + 1e-18) + xi):
            inside = not inside
        j = i
    return inside


def _seg_hits_ring(ax: float, ay: float, bx: float, by: float, ring: Sequence[Sequence[float]]) -> bool:
    n = len(ring)
    if n < 3:
        return False
    if _point_in_ring(ax, ay, ring) or _point_in_ring(bx, by, ring):
        return True
    if _point_in_ring((ax + bx) * 0.5, (ay + by) * 0.5, ring):
        return True
    for i in range(n):
        p1 = ring[i]
        p2 = ring[(i + 1) % n]
        if _segments_intersect(ax, ay, bx, by, p1[0], p1[1], p2[0], p2[1]):
            return True
    return False


def _seg_hits_polyline(ax: float, ay: float, bx: float, by: float, coords: Sequence[Sequence[float]]) -> bool:
    for i in range(len(coords) - 1):
        p1 = coords[i]
        p2 = coords[i + 1]
        if _segments_intersect(ax, ay, bx, by, p1[0], p1[1], p2[0], p2[1]):
            return True
    return False


def _seg_dist_to_polyline(ax: float, ay: float, bx: float, by: float, coords: Sequence[Sequence[float]]) -> float:
    best = float("inf")
    for i in range(len(coords) - 1):
        p1 = coords[i]
        p2 = coords[i + 1]
        d = _seg_to_seg_dist(ax, ay, bx, by, p1[0], p1[1], p2[0], p2[1])
        if d < best:
            best = d
            if best == 0.0:
                return 0.0
    return best


def _polygon_area(ring: Sequence[Sequence[float]]) -> float:
    n = len(ring)
    if n < 3:
        return 0.0
    s = 0.0
    for i in range(n):
        x1, y1 = ring[i][0], ring[i][1]
        x2, y2 = ring[(i + 1) % n][0], ring[(i + 1) % n][1]
        s += x1 * y2 - x2 * y1
    return abs(s) * 0.5


def _extract_xy_ring(feature: Any) -> Optional[List[List[float]]]:
    """Normalize a polygon/ring from dict or list form into [[x, y], ...]."""
    raw = None
    if isinstance(feature, dict):
        if "xy" in feature:
            raw = feature["xy"]
        elif "r" in feature:
            raw = feature["r"]
        elif "ring" in feature:
            raw = feature["ring"]
        elif "rings" in feature and isinstance(feature["rings"], list) and feature["rings"]:
            raw = feature["rings"][0]
        elif "coords" in feature:
            raw = feature["coords"]
        elif "polygon" in feature:
            raw = feature["polygon"]
        elif "pts" in feature:
            raw = feature["pts"]
        elif "geometry" in feature and isinstance(feature["geometry"], dict):
            geom = feature["geometry"]
            gtype = geom.get("type", "")
            gc = geom.get("coordinates", [])
            if gtype == "Polygon" and gc:
                return [list(ll_to_xy(p[1], p[0])) for p in gc[0] if len(p) >= 2]
            if gtype == "MultiPolygon" and gc and gc[0]:
                return [list(ll_to_xy(p[1], p[0])) for p in gc[0][0] if len(p) >= 2]
    elif isinstance(feature, (list, tuple)):
        raw = feature

    if not raw or not isinstance(raw, (list, tuple)):
        return None

    # Handle nested polygon-with-holes [[[x, y], ...]]
    if len(raw) > 0 and isinstance(raw[0], (list, tuple)) and len(raw[0]) > 0 and isinstance(raw[0][0], (list, tuple)):
        raw = raw[0]

    out: List[List[float]] = []
    for pt in raw:
        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
            x, y = float(pt[0]), float(pt[1])
            # Heuristic: if values look like Toronto WGS84 lon/lat, convert to local metres
            if -81.0 < x < -78.0 and 42.5 < y < 44.5:
                x, y = ll_to_xy(y, x)
            out.append([x, y])
    return out if len(out) >= 3 else None


def _extract_xy_polyline(feature: Any) -> Optional[List[List[float]]]:
    """Normalize a polyline from dict or list form into [[x, y], ...]."""
    raw = None
    if isinstance(feature, dict):
        for key in ("xy", "coords", "line", "pts"):
            if key in feature:
                raw = feature[key]
                break
        if raw is None and "geometry" in feature and isinstance(feature["geometry"], dict):
            geom = feature["geometry"]
            gtype = geom.get("type", "")
            gc = geom.get("coordinates", [])
            if gtype == "LineString":
                return [list(ll_to_xy(p[1], p[0])) for p in gc if len(p) >= 2]
            if gtype == "MultiLineString" and gc:
                return [list(ll_to_xy(p[1], p[0])) for p in gc[0] if len(p) >= 2]
    elif isinstance(feature, (list, tuple)):
        raw = feature

    if not raw or not isinstance(raw, (list, tuple)):
        return None

    out: List[List[float]] = []
    for pt in raw:
        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
            x, y = float(pt[0]), float(pt[1])
            if -81.0 < x < -78.0 and 42.5 < y < 44.5:
                x, y = ll_to_xy(y, x)
            out.append([x, y])
    return out if len(out) >= 2 else None


def _round_xy_list(pts: Sequence[Sequence[float]], decimals: int = 1) -> List[List[float]]:
    return [[round(p[0], decimals), round(p[1], decimals)] for p in pts]


class _SpatialIndex:
    """Simple 500 m grid spatial index for polylines or polygons in local metres."""

    def __init__(self, items: List[Dict[str, Any]], tile_size: float = TILE_SIZE_M) -> None:
        self.items = items
        self.tile_size = tile_size
        self.grid: Dict[Tuple[int, int], List[int]] = defaultdict(list)
        for idx, item in enumerate(items):
            bbox = item.get("bbox")
            if not bbox:
                continue
            minx, miny, maxx, maxy = bbox
            tx0 = math.floor(minx / tile_size)
            tx1 = math.floor(maxx / tile_size)
            ty0 = math.floor(miny / tile_size)
            ty1 = math.floor(maxy / tile_size)
            # Guard against huge Lake Ontario polygons blowing up grid cells
            if (tx1 - tx0 + 1) * (ty1 - ty0 + 1) > 2500:
                self.large_items = getattr(self, "large_items", [])
                self.large_items.append(idx)
                continue
            for tx in range(tx0, tx1 + 1):
                for ty in range(ty0, ty1 + 1):
                    self.grid[(tx, ty)].append(idx)
        if not hasattr(self, "large_items"):
            self.large_items: List[int] = []

    def query_bbox(self, minx: float, miny: float, maxx: float, maxy: float) -> List[Dict[str, Any]]:
        ts = self.tile_size
        tx0 = math.floor(minx / ts)
        tx1 = math.floor(maxx / ts)
        ty0 = math.floor(miny / ts)
        ty1 = math.floor(maxy / ts)
        seen = set(self.large_items)
        for tx in range(tx0, tx1 + 1):
            for ty in range(ty0, ty1 + 1):
                bucket = self.grid.get((tx, ty))
                if bucket:
                    seen.update(bucket)
        out: List[Dict[str, Any]] = []
        for idx in seen:
            item = self.items[idx]
            bx0, by0, bx1, by1 = item["bbox"]
            if bx1 >= minx and bx0 <= maxx and by1 >= miny and by0 <= maxy:
                out.append(item)
        return out


class TileLRU:
    """Thread-safe in-memory LRU cache for 500 m JSON spatial tiles."""

    def __init__(self, directory: Path, max_tiles: int = 256) -> None:
        self.directory = directory
        self.max_tiles = max_tiles
        self._cache: "OrderedDict[Tuple[int, int], List[Dict[str, Any]]]" = OrderedDict()
        self._lock = threading.Lock()

    def get_tile(self, tx: int, ty: int) -> List[Dict[str, Any]]:
        key = (tx, ty)
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None:
                self._cache.move_to_end(key)
                return hit

        path = self.directory / f"{tx}_{ty}.json"
        parsed: List[Dict[str, Any]] = []
        if path.is_file():
            try:
                raw = json.loads(path.read_text("utf-8"))
                if isinstance(raw, dict):
                    raw = raw.get("features") or raw.get("items") or raw.get("buildings") or raw.get("parcels") or []
                if isinstance(raw, list):
                    for entry in raw:
                        ring = _extract_xy_ring(entry)
                        if not ring:
                            continue
                        if isinstance(entry, dict) and isinstance(entry.get("b"), list) and len(entry["b"]) == 4:
                            bbox = (float(entry["b"][0]), float(entry["b"][1]), float(entry["b"][2]), float(entry["b"][3]))
                        else:
                            bbox = _bbox_of_coords(ring)
                        if not bbox:
                            continue
                        item: Dict[str, Any] = {"xy": ring, "bbox": bbox}
                        if isinstance(entry, dict):
                            if "h" in entry:
                                item["h"] = _clamp_finite(entry["h"], 0.0)
                            elif "height" in entry:
                                item["h"] = _clamp_finite(entry["height"], 0.0)
                            elif "DERIVED_HEIGHT" in entry:
                                item["h"] = _clamp_finite(entry["DERIVED_HEIGHT"], 0.0)
                            if "id" in entry:
                                item["id"] = entry["id"]
                        parsed.append(item)
            except Exception:
                parsed = []

        with self._lock:
            self._cache[key] = parsed
            self._cache.move_to_end(key)
            while len(self._cache) > self.max_tiles:
                self._cache.popitem(last=False)
        return parsed

    def query_bbox(self, minx: float, miny: float, maxx: float, maxy: float, cap: Optional[int] = None) -> List[Dict[str, Any]]:
        tx0 = math.floor(minx / TILE_SIZE_M)
        tx1 = math.floor(maxx / TILE_SIZE_M)
        ty0 = math.floor(miny / TILE_SIZE_M)
        ty1 = math.floor(maxy / TILE_SIZE_M)
        seen_ids = set()
        out: List[Dict[str, Any]] = []
        for tx in range(tx0, tx1 + 1):
            for ty in range(ty0, ty1 + 1):
                for item in self.get_tile(tx, ty):
                    bx0, by0, bx1, by1 = item["bbox"]
                    if bx1 < minx or bx0 > maxx or by1 < miny or by0 > maxy:
                        continue
                    dedup_key = item.get("id")
                    if dedup_key is None:
                        dedup_key = (round(bx0, 1), round(by0, 1), round(bx1, 1), round(by1, 1))
                    if dedup_key in seen_ids:
                        continue
                    seen_ids.add(dedup_key)
                    out.append(item)
                    if cap is not None and len(out) >= cap:
                        return out
        return out


class GraphRuntime:
    """Thread-safe runtime holding the walkable graph, ranked gaps, layers, and search index."""

    def __init__(self, root_dir: Path) -> None:
        self.root_dir = Path(root_dir)
        self.data_dir = self.root_dir / "data" / "processed"
        self.graph_dir = self.data_dir / "graph"
        self.layers_dir = self.data_dir / "layers"

        self.graph_loaded = False
        self.n_nodes = 0
        self.n_edges = 0

        self.nodes_x: List[float] = []
        self.nodes_y: List[float] = []
        self.node_pop: List[float] = []
        self.node_non_lane: List[int] = []
        self.adj: List[List[Tuple[int, float]]] = []
        self.snap_grid: Dict[Tuple[int, int], List[int]] = defaultdict(list)

        self.overview_bytes: bytes = b'{"gaps":[],"neighbourhoods":[],"summary":{}}'
        self.gaps: List[Dict[str, Any]] = []
        self.gaps_by_id: Dict[str, Dict[str, Any]] = {}
        self.gap_detail_cache: Dict[str, Dict[str, Any]] = {}
        self._gap_cache_lock = threading.Lock()

        self.destinations: List[Dict[str, Any]] = []
        self.dest_grid: Dict[Tuple[int, int], List[int]] = defaultdict(list)
        self.neighbourhoods: List[Dict[str, Any]] = []
        self.search_items: List[Dict[str, Any]] = []

        self.streets_idx = _SpatialIndex([])
        self.pedestrian_idx = _SpatialIndex([])
        self.railways_idx = _SpatialIndex([])
        self.expressways_idx = _SpatialIndex([])
        self.waterbodies_idx = _SpatialIndex([])
        self.parks_idx = _SpatialIndex([])

        self.building_tiles = TileLRU(self.layers_dir / "building_tiles", max_tiles=256)
        self.parcel_tiles = TileLRU(self.layers_dir / "parcel_tiles", max_tiles=256)

        self.load()

    def load(self) -> None:
        t0 = time.perf_counter()
        self._load_overview()
        self._load_ranked_gaps()
        self._load_graph()
        self._load_destinations()
        self._load_context_layers()
        self._load_neighbourhoods()
        self._build_search_index()
        elapsed = (time.perf_counter() - t0) * 1000.0
        print(
            f"[runtime] loaded graph={self.graph_loaded} nodes={self.n_nodes} "
            f"edges={self.n_edges} gaps={len(self.gaps)} dests={len(self.destinations)} "
            f"search={len(self.search_items)} in {elapsed:.0f} ms",
            flush=True,
        )

    def _load_overview(self) -> None:
        path = self.data_dir / "city_overview.json"
        if path.is_file():
            self.overview_bytes = path.read_bytes()

    def _load_ranked_gaps(self) -> None:
        path = self.data_dir / "ranked_gaps.json"
        raw: Any = None
        if path.is_file():
            raw = json.loads(path.read_text("utf-8"))
        if isinstance(raw, dict):
            raw = raw.get("gaps") or raw.get("items") or []
        if not isinstance(raw, list):
            raw = []

        self.gaps = []
        self.gaps_by_id = {}
        for i, g in enumerate(raw):
            if not isinstance(g, dict):
                continue
            gap = dict(g)
            gid = gap.get("id") or f"gap-{i + 1:03d}"
            gap["id"] = gid
            if "rank" not in gap:
                gap["rank"] = i + 1
            self._normalize_gap_coords(gap)
            self.gaps.append(gap)
            self.gaps_by_id[gid] = gap

    def _normalize_gap_coords(self, gap: Dict[str, Any]) -> None:
        """Ensure gap has consistent a/b/center in both xy and lat/lon forms."""
        def _norm_pt(obj: Any, lat_k: str, lon_k: str, x_k: str, y_k: str) -> Optional[Dict[str, float]]:
            if isinstance(obj, dict):
                if "lat" in obj and "lon" in obj:
                    lat, lon = float(obj["lat"]), float(obj["lon"])
                    x, y = ll_to_xy(lat, lon)
                    return {"lat": lat, "lon": lon, "x": x, "y": y}
                if "x" in obj and "y" in obj:
                    x, y = float(obj["x"]), float(obj["y"])
                    lat, lon = xy_to_ll(x, y)
                    return {"lat": lat, "lon": lon, "x": x, "y": y}
            elif isinstance(obj, (list, tuple)) and len(obj) >= 2:
                v0, v1 = float(obj[0]), float(obj[1])
                if -81.0 < v0 < -78.0 and 42.5 < v1 < 44.5:
                    x, y = ll_to_xy(v1, v0)
                    return {"lat": v1, "lon": v0, "x": x, "y": y}
                if 42.5 < v0 < 44.5 and -81.0 < v1 < -78.0:
                    x, y = ll_to_xy(v0, v1)
                    return {"lat": v0, "lon": v1, "x": x, "y": y}
                lat, lon = xy_to_ll(v0, v1)
                return {"lat": lat, "lon": lon, "x": v0, "y": v1}
            if lat_k in gap and lon_k in gap:
                lat, lon = float(gap[lat_k]), float(gap[lon_k])
                x, y = ll_to_xy(lat, lon)
                return {"lat": lat, "lon": lon, "x": x, "y": y}
            if x_k in gap and y_k in gap:
                x, y = float(gap[x_k]), float(gap[y_k])
                lat, lon = xy_to_ll(x, y)
                return {"lat": lat, "lon": lon, "x": x, "y": y}
            return None

        pa = _norm_pt(gap.get("point_a") or gap.get("a"), "a_lat", "a_lon", "a_x", "a_y")
        pb = _norm_pt(gap.get("point_b") or gap.get("b"), "b_lat", "b_lon", "b_x", "b_y")
        pc = _norm_pt(gap.get("center"), "lat", "lon", "x", "y")
        if pc is None and pa and pb:
            cx, cy = (pa["x"] + pb["x"]) * 0.5, (pa["y"] + pb["y"]) * 0.5
            clat, clon = xy_to_ll(cx, cy)
            pc = {"lat": clat, "lon": clon, "x": cx, "y": cy}
        if pa:
            gap["_a"] = pa
        if pb:
            gap["_b"] = pb
        if pc:
            gap["_c"] = pc

    def _load_graph(self) -> None:
        xy_path = self.graph_dir / "nodes_xy.npy"
        eu_path = self.graph_dir / "edge_u.npy"
        ev_path = self.graph_dir / "edge_v.npy"
        ed_path = self.graph_dir / "edge_d.npy"
        if not (xy_path.is_file() and eu_path.is_file() and ev_path.is_file() and ed_path.is_file()):
            self.graph_loaded = False
            return

        nodes_xy = np.load(xy_path)
        edge_u = np.load(eu_path)
        edge_v = np.load(ev_path)
        edge_d = np.load(ed_path)

        n = int(nodes_xy.shape[0])
        m = int(edge_u.shape[0])
        self.n_nodes = n
        self.n_edges = m

        xs = nodes_xy[:, 0].astype(np.float64).tolist()
        ys = nodes_xy[:, 1].astype(np.float64).tolist()
        self.nodes_x = xs
        self.nodes_y = ys

        pop_path = self.graph_dir / "node_pop.npy"
        if pop_path.is_file():
            self.node_pop = np.load(pop_path).astype(np.float64).tolist()
        else:
            self.node_pop = [0.0] * n

        nl_path = self.graph_dir / "node_non_lane.npy"
        if nl_path.is_file():
            self.node_non_lane = np.load(nl_path).astype(np.int32).tolist()
        else:
            self.node_non_lane = [1] * n

        adj: List[List[Tuple[int, float]]] = [[] for _ in range(n)]
        eu_list = edge_u.astype(np.int32).tolist()
        ev_list = edge_v.astype(np.int32).tolist()
        ed_list = edge_d.astype(np.float64).tolist()
        for u, v, d in zip(eu_list, ev_list, ed_list):
            if 0 <= u < n and 0 <= v < n and d >= 0.0:
                adj[u].append((v, d))
                adj[v].append((u, d))
        self.adj = adj

        snap_grid: Dict[Tuple[int, int], List[int]] = defaultdict(list)
        for i in range(n):
            snap_grid[(math.floor(xs[i] / SNAP_CELL_M), math.floor(ys[i] / SNAP_CELL_M))].append(i)
        self.snap_grid = snap_grid
        self.graph_loaded = True

    def _load_destinations(self) -> None:
        raw_items: List[Dict[str, Any]] = []
        dest_path = self.data_dir / "destinations.json"
        if dest_path.is_file():
            data = json.loads(dest_path.read_text("utf-8"))
            if isinstance(data, list):
                raw_items = data
            elif isinstance(data, dict):
                for dtype, key_candidates in (
                    ("ttc", ("ttc", "ttc_stops", "stops")),
                    ("school", ("schools", "school")),
                    ("library", ("libraries", "library")),
                    ("park", ("parks", "parks_rec", "park")),
                ):
                    for k in key_candidates:
                        val = data.get(k)
                        if isinstance(val, list):
                            for item in val:
                                if isinstance(item, dict):
                                    d = dict(item)
                                    d.setdefault("type", dtype)
                                    raw_items.append(d)
                            break
                if not raw_items and isinstance(data.get("destinations"), list):
                    raw_items = data["destinations"]
        else:
            for dtype, fname in (
                ("ttc", "ttc_stops.json"),
                ("school", "schools.json"),
                ("library", "libraries.json"),
                ("park", "parks_rec.json"),
            ):
                p = self.layers_dir / fname
                if not p.is_file():
                    continue
                arr = json.loads(p.read_text("utf-8"))
                if isinstance(arr, dict):
                    arr = arr.get("features") or arr.get("items") or []
                for item in arr:
                    if isinstance(item, dict):
                        d = dict(item)
                        d.setdefault("type", dtype)
                        raw_items.append(d)

        self.destinations = []
        self.dest_grid = defaultdict(list)
        for i, item in enumerate(raw_items):
            if not isinstance(item, dict):
                continue
            dtype = str(item.get("type") or item.get("category") or "ttc").lower()
            if "ttc" in dtype or "stop" in dtype or "transit" in dtype:
                dtype = "ttc"
            elif "school" in dtype:
                dtype = "school"
            elif "lib" in dtype:
                dtype = "library"
            elif "park" in dtype or "rec" in dtype:
                dtype = "park"

            if "x" in item and "y" in item:
                x, y = _clamp_finite(item["x"]), _clamp_finite(item["y"])
                lat, lon = xy_to_ll(x, y)
            elif "lat" in item and "lon" in item:
                lat, lon = _clamp_finite(item["lat"]), _clamp_finite(item["lon"])
                x, y = ll_to_xy(lat, lon)
            else:
                continue

            node = item.get("node")
            if node is None or not isinstance(node, int) or node < 0 or node >= self.n_nodes:
                node = self.snap_node(x, y) if self.graph_loaded else -1

            norm: Dict[str, Any] = {
                "id": str(item.get("id") or f"{dtype}-{i}"),
                "type": dtype,
                "name": str(item.get("name") or item.get("stop_name") or item.get("title") or dtype.title()),
                "x": round(x, 1),
                "y": round(y, 1),
                "lat": round(lat, 6),
                "lon": round(lon, 6),
                "node": int(node),
                "high_freq": bool(item.get("high_freq", False)),
            }
            if "trips_per_day" in item:
                norm["trips_per_day"] = item["trips_per_day"]
            idx = len(self.destinations)
            self.destinations.append(norm)
            self.dest_grid[_tile_key(x, y)].append(idx)

    def _load_context_layers(self) -> None:
        streets: List[Dict[str, Any]] = []
        pedestrian: List[Dict[str, Any]] = []
        railways: List[Dict[str, Any]] = []
        expressways: List[Dict[str, Any]] = []
        waterbodies: List[Dict[str, Any]] = []
        parks: List[Dict[str, Any]] = []

        ctx_path = self.data_dir / "context_layers.json"
        ctx: Dict[str, Any] = {}
        if ctx_path.is_file():
            try:
                loaded = json.loads(ctx_path.read_text("utf-8"))
                if isinstance(loaded, dict):
                    ctx = loaded
            except Exception:
                ctx = {}

        def _collect_lines(src_list: Any, target: List[Dict[str, Any]], cls_filter: Optional[str] = None) -> None:
            if not isinstance(src_list, list):
                return
            for entry in src_list:
                xy = _extract_xy_polyline(entry)
                if not xy:
                    continue
                bbox = _bbox_of_coords(xy)
                if not bbox:
                    continue
                item: Dict[str, Any] = {"xy": xy, "bbox": bbox}
                if isinstance(entry, dict):
                    if "cls" in entry:
                        item["cls"] = entry["cls"]
                    elif "class" in entry:
                        item["cls"] = entry["class"]
                    elif "ROAD_CLASS" in entry:
                        item["cls"] = entry["ROAD_CLASS"]
                    if "name" in entry:
                        item["name"] = entry["name"]
                    if "code" in entry:
                        item["code"] = entry["code"]
                if cls_filter == "rail" and "code" in item and str(item["code"]) == "2004":
                    continue
                target.append(item)

        def _collect_polys(src_list: Any, target: List[Dict[str, Any]]) -> None:
            if not isinstance(src_list, list):
                return
            for entry in src_list:
                xy = _extract_xy_ring(entry)
                if not xy:
                    continue
                bbox = _bbox_of_coords(xy)
                if not bbox:
                    continue
                item: Dict[str, Any] = {"xy": xy, "bbox": bbox}
                if isinstance(entry, dict) and "name" in entry:
                    item["name"] = entry["name"]
                target.append(item)

        _collect_lines(ctx.get("streets") or ctx.get("centreline"), streets)
        _collect_lines(ctx.get("pedestrian") or ctx.get("pedestrian_paths"), pedestrian)
        _collect_lines(ctx.get("railways") or ctx.get("rail"), railways, cls_filter="rail")
        _collect_lines(ctx.get("expressways"), expressways)
        _collect_polys(ctx.get("waterbodies") or ctx.get("water"), waterbodies)
        _collect_polys(ctx.get("parks") or ctx.get("green_spaces"), parks)

        # Fallback to data/processed/layers/*.json if context_layers omits a layer
        if not streets and (self.layers_dir / "centreline_edges.json").is_file():
            raw = json.loads((self.layers_dir / "centreline_edges.json").read_text("utf-8"))
            if isinstance(raw, list):
                for entry in raw:
                    cls_name = str(entry.get("cls") or entry.get("class") or entry.get("ROAD_CLASS") or "") if isinstance(entry, dict) else ""
                    if "expressway" in cls_name.lower() or "highway" in cls_name.lower():
                        _collect_lines([entry], expressways)
                    _collect_lines([entry], streets)

        if not expressways and streets:
            for s in streets:
                cls_name = str(s.get("cls") or "").lower()
                if "expressway" in cls_name or "highway" in cls_name:
                    expressways.append(s)

        if not railways and (self.layers_dir / "railways.json").is_file():
            raw = json.loads((self.layers_dir / "railways.json").read_text("utf-8"))
            if isinstance(raw, list):
                _collect_lines(raw, railways, cls_filter="rail")

        if not waterbodies and (self.layers_dir / "waterbodies.json").is_file():
            raw = json.loads((self.layers_dir / "waterbodies.json").read_text("utf-8"))
            if isinstance(raw, list):
                _collect_polys(raw, waterbodies)

        if not parks and (self.layers_dir / "green_spaces.json").is_file():
            raw = json.loads((self.layers_dir / "green_spaces.json").read_text("utf-8"))
            if isinstance(raw, list):
                _collect_polys(raw, parks)

        if not self.neighbourhoods and ctx.get("neighbourhoods"):
            self._parse_neighbourhood_list(ctx["neighbourhoods"])

        self.streets_idx = _SpatialIndex(streets)
        self.pedestrian_idx = _SpatialIndex(pedestrian)
        self.railways_idx = _SpatialIndex(railways)
        self.expressways_idx = _SpatialIndex(expressways)
        self.waterbodies_idx = _SpatialIndex(waterbodies)
        self.parks_idx = _SpatialIndex(parks)

    def _parse_neighbourhood_list(self, raw: Any) -> None:
        if not isinstance(raw, list):
            return
        self.neighbourhoods = []
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name") or entry.get("AREA_NAME") or ""
            if not name:
                continue
            ring = _extract_xy_ring(entry)
            if "cx" in entry and "cy" in entry:
                cx, cy = float(entry["cx"]), float(entry["cy"])
                clat, clon = xy_to_ll(cx, cy)
            elif "lat" in entry and "lon" in entry:
                clat, clon = float(entry["lat"]), float(entry["lon"])
                cx, cy = ll_to_xy(clat, clon)
            elif ring:
                cx = sum(p[0] for p in ring) / len(ring)
                cy = sum(p[1] for p in ring) / len(ring)
                clat, clon = xy_to_ll(cx, cy)
            else:
                continue
            self.neighbourhoods.append({
                "id": str(entry.get("id") or f"nbhd-{len(self.neighbourhoods) + 1}"),
                "name": str(name),
                "x": round(cx, 1),
                "y": round(cy, 1),
                "lat": round(clat, 6),
                "lon": round(clon, 6),
                "population": entry.get("pop_2021") or entry.get("population_2021") or entry.get("population"),
            })

    def _load_neighbourhoods(self) -> None:
        if self.neighbourhoods:
            return
        path = self.layers_dir / "neighbourhoods.json"
        if not path.is_file():
            return
        raw = json.loads(path.read_text("utf-8"))
        if isinstance(raw, dict):
            raw = raw.get("neighbourhoods") or raw.get("features") or []
        self._parse_neighbourhood_list(raw)

    def _build_search_index(self) -> None:
        items: List[Dict[str, Any]] = []
        for g in self.gaps:
            c = g.get("_c")
            if not c:
                continue
            title = str(g.get("title") or g.get("name") or g["id"])
            nbhd = str(g.get("neighbourhood") or "")
            gap_m = g.get("gap_m")
            sub = f"{nbhd} · {round(float(gap_m))} m gap" if nbhd and gap_m else (nbhd or f"Rank {g.get('rank', '')}")
            items.append({
                "id": g["id"],
                "type": "gap",
                "title": title,
                "subtitle": sub,
                "lat": round(c["lat"], 6),
                "lon": round(c["lon"], 6),
                "x": round(c["x"], 1),
                "y": round(c["y"], 1),
                "gap_id": g["id"],
                "rank": g.get("rank"),
                "_hay": f"{title} {nbhd} {g['id']} {g.get('barrier_type', '')}".lower(),
                "_title_l": title.lower(),
            })
        for n in self.neighbourhoods:
            pop = n.get("population")
            sub = f"Neighbourhood · {int(pop):,} residents" if pop else "Neighbourhood"
            items.append({
                "id": n["id"],
                "type": "neighbourhood",
                "title": n["name"],
                "subtitle": sub,
                "lat": n["lat"],
                "lon": n["lon"],
                "x": n["x"],
                "y": n["y"],
                "_hay": n["name"].lower(),
                "_title_l": n["name"].lower(),
            })
        for d in self.destinations:
            if d["type"] not in ("ttc", "school", "library"):
                continue
            label = {"ttc": "TTC stop", "school": "School", "library": "Library"}[d["type"]]
            items.append({
                "id": d["id"],
                "type": d["type"],
                "title": d["name"],
                "subtitle": label + (" · frequent" if d.get("high_freq") else ""),
                "lat": d["lat"],
                "lon": d["lon"],
                "x": d["x"],
                "y": d["y"],
                "_hay": f"{d['name']} {label}".lower(),
                "_title_l": d["name"].lower(),
            })
        self.search_items = items

    # ------------------------------------------------------------------
    # Graph queries & pathfinding
    # ------------------------------------------------------------------

    def snap_node(self, x: float, y: float, prefer_non_lane: bool = False, max_radius_m: float = 400.0) -> int:
        if not self.graph_loaded:
            return -1
        cx = math.floor(x / SNAP_CELL_M)
        cy = math.floor(y / SNAP_CELL_M)
        max_ring = max(1, int(math.ceil(max_radius_m / SNAP_CELL_M)))
        xs = self.nodes_x
        ys = self.nodes_y
        nl = self.node_non_lane
        best_idx = -1
        best_d2 = float("inf")
        for r in range(max_ring + 1):
            for dx in range(-r, r + 1):
                for dy in range(-r, r + 1):
                    if r > 0 and abs(dx) != r and abs(dy) != r:
                        continue
                    bucket = self.snap_grid.get((cx + dx, cy + dy))
                    if not bucket:
                        continue
                    for idx in bucket:
                        if prefer_non_lane and not nl[idx]:
                            continue
                        d2 = (xs[idx] - x) ** 2 + (ys[idx] - y) ** 2
                        if d2 < best_d2:
                            best_d2 = d2
                            best_idx = idx
            if best_idx >= 0 and math.sqrt(best_d2) <= (r * SNAP_CELL_M + SNAP_CELL_M * 0.5):
                return best_idx
        if prefer_non_lane and best_idx < 0:
            return self.snap_node(x, y, prefer_non_lane=False, max_radius_m=max_radius_m)
        return best_idx

    def _dijkstra_bounded(
        self,
        starts: Sequence[int],
        cutoff_m: float,
        extra_edges: Optional[Dict[int, List[Tuple[int, float]]]] = None,
    ) -> Dict[int, float]:
        if not self.graph_loaded or not starts:
            return {}
        adj = self.adj
        dist: Dict[int, float] = {}
        heap: List[Tuple[float, int]] = []
        for s in starts:
            if 0 <= s < self.n_nodes and s not in dist:
                dist[s] = 0.0
                heapq.heappush(heap, (0.0, s))

        while heap:
            d, u = heapq.heappop(heap)
            if d > dist.get(u, float("inf")) or d > cutoff_m:
                continue
            for v, w in adj[u]:
                nd = d + w
                if nd <= cutoff_m and nd < dist.get(v, float("inf")):
                    dist[v] = nd
                    heapq.heappush(heap, (nd, v))
            if extra_edges:
                ex = extra_edges.get(u)
                if ex:
                    for v, w in ex:
                        nd = d + w
                        if nd <= cutoff_m and nd < dist.get(v, float("inf")):
                            dist[v] = nd
                            heapq.heappush(heap, (nd, v))
        return dist

    def shortest_path_astar(
        self, u_start: int, v_goal: int, cutoff_m: float = MAX_DETOUR_CUTOFF_M
    ) -> Tuple[Optional[float], List[List[float]]]:
        """Fast A* shortest path using Euclidean heuristic."""
        if not self.graph_loaded or u_start < 0 or v_goal < 0:
            return None, []
        if u_start == v_goal:
            return 0.0, [[round(self.nodes_x[u_start], 1), round(self.nodes_y[u_start], 1)]]

        xs = self.nodes_x
        ys = self.nodes_y
        gx, gy = xs[v_goal], ys[v_goal]
        adj = self.adj

        g_score: Dict[int, float] = {u_start: 0.0}
        parent: Dict[int, int] = {}
        h0 = math.hypot(xs[u_start] - gx, ys[u_start] - gy)
        heap: List[Tuple[float, float, int]] = [(h0, 0.0, u_start)]

        found = False
        while heap:
            f, g, u = heapq.heappop(heap)
            if g > g_score.get(u, float("inf")):
                continue
            if u == v_goal:
                found = True
                break
            if g > cutoff_m:
                continue
            for v, w in adj[u]:
                ng = g + w
                if ng <= cutoff_m and ng < g_score.get(v, float("inf")):
                    g_score[v] = ng
                    parent[v] = u
                    hv = math.hypot(xs[v] - gx, ys[v] - gy)
                    if ng + hv <= cutoff_m:
                        heapq.heappush(heap, (ng + hv, ng, v))

        if not found:
            return None, []

        path: List[List[float]] = []
        cur = v_goal
        while True:
            path.append([round(xs[cur], 1), round(ys[cur], 1)])
            if cur == u_start:
                break
            cur = parent[cur]
        path.reverse()
        return g_score[v_goal], path

    def _build_isochrone_ring(
        self, cx: float, cy: float, dist_map: Dict[int, float], radius_m: float, n_sectors: int = 72
    ) -> List[List[float]]:
        """Build a clean, closed, non-self-intersecting walk-area polygon in < 1 ms."""
        if not dist_map:
            return []
        xs = self.nodes_x
        ys = self.nodes_y
        sectors = [0.0] * n_sectors
        two_pi = 2.0 * math.pi
        inv_step = n_sectors / two_pi

        for node, d in dist_map.items():
            if d > radius_m:
                continue
            dx = xs[node] - cx
            dy = ys[node] - cy
            r = math.hypot(dx, dy)
            # Include a small local buffer proportional to remaining budget (capped at 75 m)
            eff_r = r + min(radius_m - d, 75.0)
            if eff_r <= 0.0:
                continue
            ang = math.atan2(dy, dx)
            if ang < 0.0:
                ang += two_pi
            s = int(ang * inv_step) % n_sectors
            if eff_r > sectors[s]:
                sectors[s] = eff_r
            # Slight angular spread so sparse sectors stay visually connected
            spread = eff_r * 0.90
            s_prev = (s - 1) % n_sectors
            s_next = (s + 1) % n_sectors
            if spread > sectors[s_prev]:
                sectors[s_prev] = spread
            if spread > sectors[s_next]:
                sectors[s_next] = spread

        # One gentle circular smoothing pass
        smoothed = [
            0.2 * sectors[(i - 1) % n_sectors] + 0.6 * sectors[i] + 0.2 * sectors[(i + 1) % n_sectors]
            for i in range(n_sectors)
        ]

        ring: List[List[float]] = []
        for i in range(n_sectors):
            r = max(smoothed[i], 30.0)
            ang = (i + 0.5) / inv_step
            ring.append([round(cx + r * math.cos(ang), 1), round(cy + r * math.sin(ang), 1)])
        if ring:
            ring.append(ring[0][:])
        return ring

    def _build_isochrones_bundle(self, cx: float, cy: float, dist_map: Dict[int, float]) -> Dict[str, Any]:
        bundle: Dict[str, Any] = {}
        for m in ISOCHRONE_MINUTES:
            bundle[str(m)] = self._build_isochrone_ring(cx, cy, dist_map, ISOCHRONE_RADII[m])
        bundle["polygon"] = bundle["10"]
        return bundle

    def _build_reach_segments(
        self,
        dist_map: Dict[int, float],
        cutoff_m: float,
        extra_edges: Optional[Dict[int, List[Tuple[int, float]]]] = None,
        max_segs: int = 1800,
    ) -> List[List[float]]:
        """Return reachable street segments [[x1, y1, x2, y2], ...] clipped at cutoff_m."""
        if not dist_map:
            return []
        xs = self.nodes_x
        ys = self.nodes_y
        adj = self.adj
        segs: List[List[float]] = []

        for u, du in dist_map.items():
            if du >= cutoff_m:
                continue
            x1 = xs[u]
            y1 = ys[u]
            for v, w in adj[u]:
                if w <= 0.0:
                    continue
                dv = dist_map.get(v)
                if dv is not None and dv <= cutoff_m:
                    if u < v:
                        segs.append([round(x1, 1), round(y1, 1), round(xs[v], 1), round(ys[v], 1)])
                        if len(segs) >= max_segs:
                            return segs
                else:
                    t = (cutoff_m - du) / w
                    if t <= 0.0:
                        continue
                    if t > 1.0:
                        t = 1.0
                    x2 = x1 + t * (xs[v] - x1)
                    y2 = y1 + t * (ys[v] - y1)
                    segs.append([round(x1, 1), round(y1, 1), round(x2, 1), round(y2, 1)])
                    if len(segs) >= max_segs:
                        return segs

            if extra_edges:
                ex = extra_edges.get(u)
                if ex:
                    for v, w in ex:
                        if w <= 0.0:
                            continue
                        dv = dist_map.get(v)
                        if dv is not None and dv <= cutoff_m:
                            if u < v:
                                segs.append([round(x1, 1), round(y1, 1), round(xs[v], 1), round(ys[v], 1)])
                                if len(segs) >= max_segs:
                                    return segs
                        else:
                            t = (cutoff_m - du) / w
                            if t <= 0.0:
                                continue
                            if t > 1.0:
                                t = 1.0
                            x2 = x1 + t * (xs[v] - x1)
                            y2 = y1 + t * (ys[v] - y1)
                            segs.append([round(x1, 1), round(y1, 1), round(x2, 1), round(y2, 1)])
                            if len(segs) >= max_segs:
                                return segs
        return segs

    def _build_reach_bundle(
        self,
        dist_map: Dict[int, float],
        extra_edges: Optional[Dict[int, List[Tuple[int, float]]]] = None,
    ) -> Dict[str, List[List[float]]]:
        return {
            str(m): self._build_reach_segments(dist_map, ISOCHRONE_RADII[m], extra_edges=extra_edges)
            for m in ISOCHRONE_MINUTES
        }

    def _query_destinations_in_radius(self, cx: float, cy: float, radius_m: float) -> List[Dict[str, Any]]:
        tx0 = math.floor((cx - radius_m) / TILE_SIZE_M)
        tx1 = math.floor((cx + radius_m) / TILE_SIZE_M)
        ty0 = math.floor((cy - radius_m) / TILE_SIZE_M)
        ty1 = math.floor((cy + radius_m) / TILE_SIZE_M)
        r2 = radius_m * radius_m
        out: List[Dict[str, Any]] = []
        for tx in range(tx0, tx1 + 1):
            for ty in range(ty0, ty1 + 1):
                bucket = self.dest_grid.get((tx, ty))
                if not bucket:
                    continue
                for idx in bucket:
                    d = self.destinations[idx]
                    if (d["x"] - cx) ** 2 + (d["y"] - cy) ** 2 <= r2:
                        out.append(d)
        return out

    def _compute_unlocked_destinations(
        self,
        cx: float,
        cy: float,
        before_dist: Dict[int, float],
        after_dist: Dict[int, float],
        cutoff_m: float = 1125.0,
        limit: int = 80,
    ) -> List[Dict[str, Any]]:
        cands = self._query_destinations_in_radius(cx, cy, cutoff_m + 150.0)
        out: List[Dict[str, Any]] = []
        seen_names = set()
        for d in cands:
            node = d.get("node", -1)
            bd = before_dist.get(node)
            ad = after_dist.get(node)
            if ad is None or ad > cutoff_m:
                continue
            newly_unlocked = bd is None or bd > 750.0 and ad <= 750.0
            saved_m = (bd - ad) if bd is not None else max(0.0, 900.0 - ad)
            if not newly_unlocked and saved_m < 25.0:
                continue
            dedup_key = (d["type"], d["name"])
            if dedup_key in seen_names:
                continue
            seen_names.add(dedup_key)
            before_m = round(bd, 1) if bd is not None else None
            after_m = round(ad, 1)
            out.append({
                "id": d["id"],
                "type": d["type"],
                "name": d["name"],
                "x": d["x"],
                "y": d["y"],
                "lat": d["lat"],
                "lon": d["lon"],
                "high_freq": d["high_freq"],
                "before_m": before_m,
                "after_m": after_m,
                "before_min": round(bd / M_PER_MIN, 1) if bd is not None else None,
                "after_min": round(ad / M_PER_MIN, 1),
                "saved_m": round(max(0.0, saved_m), 1),
                "saved_min": round(max(0.0, saved_m) / M_PER_MIN, 1),
                "newly_unlocked": bool(newly_unlocked),
            })
        out.sort(key=lambda item: (not item["newly_unlocked"], -item["saved_m"], item["after_m"]))
        return out[:limit]

    # ------------------------------------------------------------------
    # Public API methods
    # ------------------------------------------------------------------

    def health(self) -> Dict[str, Any]:
        return {
            "ok": True,
            "graph_loaded": self.graph_loaded,
            "gaps": len(self.gaps),
            "nodes": self.n_nodes,
            "edges": self.n_edges,
        }

    def get_local_layers(
        self,
        cx: float,
        cy: float,
        radius_m: float = DEFAULT_LOCAL_RADIUS_M,
        building_radius_m: float = DEFAULT_BUILDING_RADIUS_M,
        building_cap: int = DEFAULT_BUILDING_CAP,
    ) -> Dict[str, Any]:
        clat, clon = xy_to_ll(cx, cy)
        minx, miny = cx - radius_m, cy - radius_m
        maxx, maxy = cx + radius_m, cy + radius_m

        def _fmt_lines(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
            out = []
            for it in items:
                d: Dict[str, Any] = {"xy": _round_xy_list(it["xy"])}
                if "cls" in it:
                    d["cls"] = it["cls"]
                if "name" in it:
                    d["name"] = it["name"]
                out.append(d)
            return out

        def _fmt_polys(items: List[Dict[str, Any]], include_h: bool = False) -> List[Dict[str, Any]]:
            out = []
            for it in items:
                d: Dict[str, Any] = {"xy": _round_xy_list(it["xy"])}
                if include_h and "h" in it:
                    d["h"] = round(it["h"], 1)
                if "name" in it:
                    d["name"] = it["name"]
                out.append(d)
            return out

        b_minx, b_miny = cx - building_radius_m, cy - building_radius_m
        b_maxx, b_maxy = cx + building_radius_m, cy + building_radius_m
        buildings_raw = self.building_tiles.query_bbox(b_minx, b_miny, b_maxx, b_maxy, cap=building_cap)
        dests = self._query_destinations_in_radius(cx, cy, radius_m)

        return {
            "center": {"x": round(cx, 1), "y": round(cy, 1), "lat": round(clat, 6), "lon": round(clon, 6)},
            "radius_m": round(radius_m, 1),
            "streets": _fmt_lines(self.streets_idx.query_bbox(minx, miny, maxx, maxy)),
            "pedestrian": _fmt_lines(self.pedestrian_idx.query_bbox(minx, miny, maxx, maxy)),
            "railways": _fmt_lines(self.railways_idx.query_bbox(minx, miny, maxx, maxy)),
            "expressways": _fmt_lines(self.expressways_idx.query_bbox(minx, miny, maxx, maxy)),
            "waterbodies": _fmt_polys(self.waterbodies_idx.query_bbox(minx, miny, maxx, maxy)),
            "parks": _fmt_polys(self.parks_idx.query_bbox(minx, miny, maxx, maxy)),
            "buildings": _fmt_polys(buildings_raw, include_h=True),
            "destinations": dests,
        }

    def get_area(self, lat: float, lon: float, radius_m: float = DEFAULT_LOCAL_RADIUS_M) -> Dict[str, Any]:
        radius_m = max(250.0, min(radius_m, 3500.0))
        cx, cy = ll_to_xy(lat, lon)
        b_radius = min(radius_m, DEFAULT_BUILDING_RADIUS_M)
        layers = self.get_local_layers(cx, cy, radius_m=radius_m, building_radius_m=b_radius)

        nearby_gaps: List[Dict[str, Any]] = []
        r2 = (radius_m * 1.1) ** 2
        for g in self.gaps:
            c = g.get("_c")
            if not c:
                continue
            if (c["x"] - cx) ** 2 + (c["y"] - cy) ** 2 <= r2:
                nearby_gaps.append({k: v for k, v in g.items() if not k.startswith("_")})

        return {
            "center": {"lat": round(lat, 6), "lon": round(lon, 6), "x": round(cx, 1), "y": round(cy, 1)},
            "radius_m": round(radius_m, 1),
            "local_layers": layers,
            "nearby_gaps": nearby_gaps,
            "destinations": layers["destinations"],
        }

    def get_gap_detail(self, gap_id: str) -> Optional[Dict[str, Any]]:
        gap = self.gaps_by_id.get(gap_id)
        if not gap:
            return None

        with self._gap_cache_lock:
            cached = self.gap_detail_cache.get(gap_id)
            if cached is not None:
                return cached

        pa = gap.get("_a")
        pb = gap.get("_b")
        pc = gap.get("_c")
        if not pc:
            return None
        cx, cy = pc["x"], pc["y"]
        if not pa:
            pa = {"x": cx - 10.0, "y": cy, "lat": pc["lat"], "lon": pc["lon"]}
        if not pb:
            pb = {"x": cx + 10.0, "y": cy, "lat": pc["lat"], "lon": pc["lon"]}

        gap_len = float(gap.get("gap_m") or math.hypot(pb["x"] - pa["x"], pb["y"] - pa["y"]))
        detour_m = float(gap.get("detour_m") or 0.0)

        pa_raw = gap.get("point_a") or gap.get("a")
        pb_raw = gap.get("point_b") or gap.get("b")
        ua = gap.get("node_a")
        if not isinstance(ua, int) and isinstance(pa_raw, dict) and isinstance(pa_raw.get("node"), int):
            ua = pa_raw["node"]
        if not isinstance(ua, int):
            ua = self.snap_node(pa["x"], pa["y"])
        ub = gap.get("node_b")
        if not isinstance(ub, int) and isinstance(pb_raw, dict) and isinstance(pb_raw.get("node"), int):
            ub = pb_raw["node"]
        if not isinstance(ub, int):
            ub = self.snap_node(pb["x"], pb["y"])

        # Detour route
        detour_coords: List[List[float]] = []
        raw_detour = gap.get("detour_coords") or gap.get("detour_xy") or gap.get("detour_route")
        if isinstance(raw_detour, dict):
            raw_detour = raw_detour.get("coords") or raw_detour.get("xy")
        if isinstance(raw_detour, list) and len(raw_detour) >= 2:
            norm = _extract_xy_polyline(raw_detour)
            if norm:
                detour_coords = _round_xy_list(norm)
        if not detour_coords and self.graph_loaded and ua >= 0 and ub >= 0:
            found_len, path_xy = self.shortest_path_astar(ua, ub, cutoff_m=MAX_DETOUR_CUTOFF_M)
            if path_xy:
                detour_coords = path_xy
                if detour_m <= 0.0 and found_len is not None:
                    detour_m = found_len
        if not detour_coords:
            detour_coords = [[round(pa["x"], 1), round(pa["y"], 1)], [round(pb["x"], 1), round(pb["y"], 1)]]

        # Before/after walk-area isochrones from gap midpoint/endpoints
        if self.graph_loaded and ua >= 0 and ub >= 0:
            before_dist = self._dijkstra_bounded([ua], ISOCHRONE_RADII[15])
            extra = {ua: [(ub, gap_len)], ub: [(ua, gap_len)]}
            after_dist = self._dijkstra_bounded([ua], ISOCHRONE_RADII[15], extra_edges=extra)
            before_iso = self._build_isochrones_bundle(cx, cy, before_dist)
            after_iso = self._build_isochrones_bundle(cx, cy, after_dist)
            before_reach = self._build_reach_bundle(before_dist)
            after_reach = self._build_reach_bundle(after_dist, extra_edges=extra)
            unlocked = self._compute_unlocked_destinations(cx, cy, before_dist, after_dist)
        else:
            before_iso = {"5": [], "10": [], "15": [], "polygon": []}
            after_iso = {"5": [], "10": [], "15": [], "polygon": []}
            before_reach = {"5": [], "10": [], "15": []}
            after_reach = {"5": [], "10": [], "15": []}
            unlocked = gap.get("unlocked_destinations") or []

        public_gap = {k: v for k, v in gap.items() if not k.startswith("_")}
        local_layers = self.get_local_layers(
            cx, cy,
            radius_m=DEFAULT_LOCAL_RADIUS_M,
            building_radius_m=DEFAULT_BUILDING_RADIUS_M,
            building_cap=DEFAULT_BUILDING_CAP,
        )

        detail = {
            "gap": public_gap,
            "detour_route": {
                "coords": detour_coords,
                "length_m": round(detour_m, 1),
                "walk_min": round(detour_m / M_PER_MIN, 1),
            },
            "shortcut_line": {
                "a": [round(pa["x"], 1), round(pa["y"], 1)],
                "b": [round(pb["x"], 1), round(pb["y"], 1)],
                "coords": [[round(pa["x"], 1), round(pa["y"], 1)], [round(pb["x"], 1), round(pb["y"], 1)]],
                "length_m": round(gap_len, 1),
                "walk_min": round(gap_len / M_PER_MIN, 1),
            },
            "before_isochrone": before_iso,
            "after_isochrone": after_iso,
            "before_reach": before_reach,
            "after_reach": after_reach,
            "unlocked_destinations": unlocked,
            "local_layers": local_layers,
        }

        with self._gap_cache_lock:
            self.gap_detail_cache[gap_id] = detail
        return detail

    def search(self, query: str, limit: int = 20) -> Dict[str, Any]:
        q = (query or "").strip().lower()
        limit = max(1, min(int(limit), 50))
        if not q:
            top = [
                {k: v for k, v in it.items() if not k.startswith("_")}
                for it in self.search_items[: min(limit, 12)]
                if it["type"] == "gap"
            ]
            return {"query": "", "results": top}

        scored: List[Tuple[int, Dict[str, Any]]] = []
        for it in self.search_items:
            hay = it["_hay"]
            if q not in hay:
                continue
            tl = it["_title_l"]
            score = 0
            if tl == q:
                score = 100
            elif tl.startswith(q):
                score = 80
            elif f" {q}" in tl:
                score = 60
            else:
                score = 30
            if it["type"] == "gap":
                score += 18
            elif it["type"] == "neighbourhood":
                score += 10
            elif it["type"] == "ttc":
                score += 4
            scored.append((score, it))

        scored.sort(key=lambda pair: (-pair[0], pair[1].get("rank") or 9999, pair[1]["title"]))
        results = [{k: v for k, v in it.items() if not k.startswith("_")} for _, it in scored[:limit]]
        return {"query": query, "results": results}

    def _check_link_feasibility(self, ax: float, ay: float, bx: float, by: float) -> Tuple[bool, str, List[str], List[str], Dict[str, Any]]:
        pad = 25.0
        minx = min(ax, bx) - pad
        maxx = max(ax, bx) + pad
        miny = min(ay, by) - pad
        maxy = max(ay, by) + pad

        # Buildings (hard block)
        b_hits = 0
        for b in self.building_tiles.query_bbox(minx, miny, maxx, maxy, cap=400):
            if _seg_hits_ring(ax, ay, bx, by, b["xy"]):
                b_hits += 1

        # Expressways (hard block within 18 m)
        ex_hits = 0
        for ex in self.expressways_idx.query_bbox(minx, miny, maxx, maxy):
            if _seg_dist_to_polyline(ax, ay, bx, by, ex["xy"]) <= EXPRESSWAY_BUFFER_M:
                ex_hits += 1

        # Rail tracks (caution - grade separation required)
        rail_hits = 0
        for rl in self.railways_idx.query_bbox(minx, miny, maxx, maxy):
            if _seg_hits_polyline(ax, ay, bx, by, rl["xy"]):
                rail_hits += 1

        # Waterbodies (caution - footbridge required)
        water_hits = 0
        for wb in self.waterbodies_idx.query_bbox(minx, miny, maxx, maxy):
            if _seg_hits_ring(ax, ay, bx, by, wb["xy"]):
                water_hits += 1

        # Property parcels (caution - easement/acquisition may be needed)
        parcel_hits = 0
        for pc in self.parcel_tiles.query_bbox(minx, miny, maxx, maxy, cap=400):
            if _seg_hits_ring(ax, ay, bx, by, pc["xy"]):
                parcel_hits += 1

        blockers: List[str] = []
        warnings: List[str] = []
        if b_hits:
            blockers.append(f"Intersects {b_hits} building footprint{'s' if b_hits != 1 else ''}")
        if ex_hits:
            blockers.append("Within 18 m of an expressway corridor")
        if rail_hits:
            warnings.append(f"Crosses {rail_hits} active rail track{'s' if rail_hits != 1 else ''} (bridge/underpass needed)")
        if water_hits:
            warnings.append("Crosses a waterbody or ravine (footbridge needed)")
        if parcel_hits:
            warnings.append(f"Crosses {parcel_hits} property parcel{'s' if parcel_hits != 1 else ''}")

        feasible = len(blockers) == 0
        status = "blocked" if not feasible else ("caution" if warnings else "clear")
        checks = {
            "building": {"hit": b_hits > 0, "count": b_hits},
            "rail": {"hit": rail_hits > 0, "count": rail_hits},
            "water": {"hit": water_hits > 0, "count": water_hits},
            "expressway": {"hit": ex_hits > 0, "count": ex_hits},
            "parcel": {"hit": parcel_hits > 0, "count": parcel_hits},
        }
        return feasible, status, warnings, blockers, checks

    def evaluate_links(self, center: Optional[Dict[str, Any]], raw_links: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        t0 = time.perf_counter()
        links = list(raw_links or [])[:MAX_EVAL_LINKS]

        if isinstance(center, dict) and "lat" in center and "lon" in center:
            clat, clon = float(center["lat"]), float(center["lon"])
            cx, cy = ll_to_xy(clat, clon)
        elif links and isinstance(links[0].get("a"), dict):
            clat = float(links[0]["a"]["lat"])
            clon = float(links[0]["a"]["lon"])
            cx, cy = ll_to_xy(clat, clon)
        else:
            clat, clon = LAT0, LON0
            cx, cy = 0.0, 0.0

        evaluated_links: List[Dict[str, Any]] = []
        extra_edges: Dict[int, List[Tuple[int, float]]] = defaultdict(list)
        anchor_nodes: List[int] = []
        feasible_count = 0
        total_len = 0.0
        ratios: List[float] = []

        for idx, lk in enumerate(links):
            pa = lk.get("a") or {}
            pb = lk.get("b") or {}
            a_lat, a_lon = float(pa["lat"]), float(pa["lon"])
            b_lat, b_lon = float(pb["lat"]), float(pb["lon"])
            ax, ay = ll_to_xy(a_lat, a_lon)
            bx, by = ll_to_xy(b_lat, b_lon)

            na = self.snap_node(ax, ay) if self.graph_loaded else -1
            nb = self.snap_node(bx, by) if self.graph_loaded else -1
            a_snap = math.hypot(self.nodes_x[na] - ax, self.nodes_y[na] - ay) if na >= 0 else 0.0
            b_snap = math.hypot(self.nodes_x[nb] - bx, self.nodes_y[nb] - by) if nb >= 0 else 0.0

            length_m = math.hypot(bx - ax, by - ay)
            total_len += length_m
            feasible, status, warnings, blockers, checks = self._check_link_feasibility(ax, ay, bx, by)

            detour_m: Optional[float] = None
            detour_route: List[List[float]] = []
            if self.graph_loaded and na >= 0 and nb >= 0 and na != nb:
                detour_m, detour_route = self.shortest_path_astar(na, nb, cutoff_m=MAX_DETOUR_CUTOFF_M)

            ratio = round(detour_m / max(length_m, 1.0), 2) if detour_m is not None else None
            if ratio is not None:
                ratios.append(ratio)

            if feasible:
                feasible_count += 1
                if na >= 0 and nb >= 0 and na != nb:
                    extra_edges[na].append((nb, length_m))
                    extra_edges[nb].append((na, length_m))
            if na >= 0:
                anchor_nodes.append(na)

            evaluated_links.append({
                "index": idx,
                "a": {"lat": round(a_lat, 6), "lon": round(a_lon, 6), "x": round(ax, 1), "y": round(ay, 1), "node": na, "snap_m": round(a_snap, 1)},
                "b": {"lat": round(b_lat, 6), "lon": round(b_lon, 6), "x": round(bx, 1), "y": round(by, 1), "node": nb, "snap_m": round(b_snap, 1)},
                "length_m": round(length_m, 1),
                "walk_min": round(length_m / M_PER_MIN, 2),
                "feasible": feasible,
                "status": status,
                "warnings": warnings,
                "blockers": blockers,
                "checks": checks,
                "detour_m": round(detour_m, 1) if detour_m is not None else None,
                "detour_min": round(detour_m / M_PER_MIN, 1) if detour_m is not None else None,
                "detour_ratio": ratio,
                "detour_route": detour_route,
            })

        start_node = anchor_nodes[0] if anchor_nodes else (self.snap_node(cx, cy) if self.graph_loaded else -1)
        starts = [start_node] if start_node >= 0 else []

        before_dist = self._dijkstra_bounded(starts, ISOCHRONE_RADII[15]) if starts else {}
        after_dist = self._dijkstra_bounded(starts, ISOCHRONE_RADII[15], extra_edges=extra_edges) if starts else {}

        before_iso = self._build_isochrones_bundle(cx, cy, before_dist)
        after_iso = self._build_isochrones_bundle(cx, cy, after_dist)
        before_reach = self._build_reach_bundle(before_dist)
        after_reach = self._build_reach_bundle(after_dist, extra_edges=extra_edges)

        before_area = _polygon_area(before_iso["10"]) if before_iso["10"] else 0.0
        after_area = _polygon_area(after_iso["10"]) if after_iso["10"] else 0.0

        res_before_10 = sum(self.node_pop[n] for n, d in before_dist.items() if d <= 750.0)
        res_after_10 = sum(self.node_pop[n] for n, d in after_dist.items() if d <= 750.0)
        res_newly = max(0.0, res_after_10 - res_before_10)

        daily_res_min_saved = 0.0
        for n, ad in after_dist.items():
            bd = before_dist.get(n)
            if bd is not None and bd - ad > 30.0:
                daily_res_min_saved += self.node_pop[n] * ((bd - ad) / M_PER_MIN) * 0.45
            elif bd is None and ad <= 750.0:
                daily_res_min_saved += self.node_pop[n] * ((900.0 - ad) / M_PER_MIN) * 0.25

        unlocked = self._compute_unlocked_destinations(cx, cy, before_dist, after_dist)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        return {
            "ok": True,
            "elapsed_ms": round(elapsed_ms, 2),
            "center": {"lat": round(clat, 6), "lon": round(clon, 6), "x": round(cx, 1), "y": round(cy, 1)},
            "links": evaluated_links,
            "summary": {
                "total_links": len(evaluated_links),
                "feasible_links": feasible_count,
                "total_length_m": round(total_len, 1),
                "residents_within_10": int(round(res_after_10)),
                "residents_newly_reached": int(round(res_newly)),
                "daily_res_min_saved": round(daily_res_min_saved, 1),
                "avg_detour_ratio": round(sum(ratios) / len(ratios), 2) if ratios else 0.0,
                "before_area_m2": round(before_area, 0),
                "after_area_m2": round(after_area, 0),
                "area_gain_m2": round(max(0.0, after_area - before_area), 0),
            },
            "before_isochrone": before_iso,
            "after_isochrone": after_iso,
            "before_reach": before_reach,
            "after_reach": after_reach,
            "unlocked_destinations": unlocked,
        }
