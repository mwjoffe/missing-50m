#!/usr/bin/env python3
"""Discover, guard-filter, impact-score, OSM-verify, and rank Toronto's top 96 pedestrian gaps.

Pure Python 3 stdlib + numpy + requests.
"""
from __future__ import annotations

import heapq
import json
import math
import os
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from geo_utils import (
    TILE_SIZE_M,
    WALK_M_PER_MIN,
    bbox_intersects,
    bbox_of_pts,
    build_walkshed_polygon,
    dp_simplify,
    point_in_ring,
    point_to_segment_dist,
    segment_intersects_ring,
    segment_to_segment_dist,
    segments_intersect,
    shrink_ring,
    tile_range_for_bbox,
    xy_to_ll,
)
from osm_verify import OsmAuditor

ROOT = Path(__file__).resolve().parent.parent
PROC_DIR = ROOT / "data" / "processed"
LAYERS_DIR = PROC_DIR / "layers"
GRAPH_DIR = PROC_DIR / "graph"
PARCEL_TILES_DIR = LAYERS_DIR / "parcel_tiles"
BUILDING_TILES_DIR = LAYERS_DIR / "building_tiles"

# Search parameters matching HOW_TO_RECREATE.md Section 5
MIN_GAP_M = 10.0
MAX_GAP_M = 85.0
MIN_DETOUR_M = 300.0
MAX_DETOUR_SEARCH_M = 4500.0
MIN_DETOUR_RATIO = 4.5
ARTERIAL_MIN_DETOUR_M = 380.0
ARTERIAL_MIN_RATIO = 5.5
CLUSTER_RADIUS_M = 135.0
IMPACT_LOCAL_RADIUS_M = 950.0
TOP_IMPACT_CANDIDATES = 360
TOP_OSM_AUDIT_MAX = 360
TOP_N_GAPS = 96

CROSSABLE_CLASSES = {
    "local",
    "collector",
    "laneway",
    "other",
    "pending",
    "access road",
}

ARTERIAL_CLASSES = {
    "major arterial",
    "minor arterial",
    "major arterial ramp",
    "minor arterial ramp",
}

TYPE_BONUS = {
    "fence_lot": 18.0,
    "park_school": 16.0,
    "rail_corridor": 14.0,
    "water_ravine": 14.0,
    "sidewalk_arterial": 0.0,
}


def log(msg: str) -> None:
    print(f"[gaps] {msg}", flush=True)


def load_json(path: Path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, obj, compact: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        if compact:
            json.dump(obj, f, separators=(",", ":"))
        else:
            json.dump(obj, f, indent=2)
    os.replace(tmp, path)


class TileCache:
    """Bounded LRU-ish JSON tile cache for 500 m parcel/building tiles."""
    def __init__(self, tile_dir: Path, max_tiles: int = 400) -> None:
        self.tile_dir = tile_dir
        self.max_tiles = max_tiles
        self._cache: Dict[Tuple[int, int], list] = {}

    def query_bbox(self, bbox: Tuple[float, float, float, float], pad: float = 0.0) -> List[dict]:
        b = (bbox[0] - pad, bbox[1] - pad, bbox[2] + pad, bbox[3] + pad)
        tx0, ty0, tx1, ty1 = tile_range_for_bbox(b, TILE_SIZE_M)
        out: List[dict] = []
        seen_ids: Set[int] = set()
        for tx in range(tx0, tx1 + 1):
            for ty in range(ty0, ty1 + 1):
                key = (tx, ty)
                items = self._cache.get(key)
                if items is None:
                    p = self.tile_dir / f"{tx}_{ty}.json"
                    if p.exists():
                        with open(p, "r", encoding="utf-8") as f:
                            items = json.load(f)
                    else:
                        items = []
                    if len(self._cache) >= self.max_tiles:
                        # Drop oldest ~25%
                        for k in list(self._cache.keys())[: self.max_tiles // 4]:
                            del self._cache[k]
                    self._cache[key] = items
                for it in items:
                    oid = id(it)
                    if oid in seen_ids:
                        continue
                    ib = it.get("b")
                    if ib and bbox_intersects((ib[0], ib[1], ib[2], ib[3]), b):
                        seen_ids.add(oid)
                        out.append(it)
        return out


class SegIndex:
    """Simple spatial grid of line segments for fast barrier intersection checks."""
    def __init__(self, cell: float = 150.0) -> None:
        self.cell = cell
        self.segs: List[Tuple[float, float, float, float, str, str]] = []
        self.grid: Dict[Tuple[int, int], List[int]] = defaultdict(list)

    def add_polyline(self, pts: Sequence[Sequence[float]], cls: str = "", name: str = "") -> None:
        cell = self.cell
        for i in range(len(pts) - 1):
            ax, ay = float(pts[i][0]), float(pts[i][1])
            bx, by = float(pts[i + 1][0]), float(pts[i + 1][1])
            sid = len(self.segs)
            self.segs.append((ax, ay, bx, by, cls, name))
            tx0 = int(math.floor(min(ax, bx) / cell))
            ty0 = int(math.floor(min(ay, by) / cell))
            tx1 = int(math.floor(max(ax, bx) / cell))
            ty1 = int(math.floor(max(ay, by) / cell))
            for tx in range(tx0, tx1 + 1):
                for ty in range(ty0, ty1 + 1):
                    self.grid[(tx, ty)].append(sid)

    def query(self, ax: float, ay: float, bx: float, by: float, pad: float = 0.0) -> List[Tuple[float, float, float, float, str, str]]:
        cell = self.cell
        tx0 = int(math.floor((min(ax, bx) - pad) / cell))
        ty0 = int(math.floor((min(ay, by) - pad) / cell))
        tx1 = int(math.floor((max(ax, bx) + pad) / cell))
        ty1 = int(math.floor((max(ay, by) + pad) / cell))
        seen: Set[int] = set()
        out = []
        for tx in range(tx0, tx1 + 1):
            for ty in range(ty0, ty1 + 1):
                for sid in self.grid.get((tx, ty), ()):
                    if sid not in seen:
                        seen.add(sid)
                        out.append(self.segs[sid])
        return out


class PolyIndex:
    """Spatial grid for polygon rings (waterbodies, green spaces)."""
    def __init__(self, cell: float = 250.0) -> None:
        self.cell = cell
        self.polys: List[Tuple[List[List[float]], Tuple[float, float, float, float], str]] = []
        self.grid: Dict[Tuple[int, int], List[int]] = defaultdict(list)

    def add_ring(self, ring: List[List[float]], name: str = "") -> None:
        if len(ring) < 4:
            return
        bb = bbox_of_pts(ring)
        pid = len(self.polys)
        self.polys.append((ring, bb, name))
        cell = self.cell
        tx0 = int(math.floor(bb[0] / cell))
        ty0 = int(math.floor(bb[1] / cell))
        tx1 = int(math.floor(bb[2] / cell))
        ty1 = int(math.floor(bb[3] / cell))
        # For huge Lake Ontario rings, cap grid cells by using bbox only in a separate list
        if (tx1 - tx0 + 1) * (ty1 - ty0 + 1) > 2500:
            self.large_polys.append(pid)
            return
        for tx in range(tx0, tx1 + 1):
            for ty in range(ty0, ty1 + 1):
                self.grid[(tx, ty)].append(pid)

    def __post_init__(self) -> None:
        pass

    def reset_large(self) -> None:
        self.large_polys: List[int] = []

    def query(self, bbox: Tuple[float, float, float, float], pad: float = 0.0) -> List[Tuple[List[List[float]], Tuple[float, float, float, float], str]]:
        b = (bbox[0] - pad, bbox[1] - pad, bbox[2] + pad, bbox[3] + pad)
        cell = self.cell
        tx0 = int(math.floor(b[0] / cell))
        ty0 = int(math.floor(b[1] / cell))
        tx1 = int(math.floor(b[2] / cell))
        ty1 = int(math.floor(b[3] / cell))
        seen: Set[int] = set()
        out = []
        for pid in self.large_polys:
            ring, bb, name = self.polys[pid]
            if bbox_intersects(bb, b):
                out.append((ring, bb, name))
        for tx in range(tx0, tx1 + 1):
            for ty in range(ty0, ty1 + 1):
                for pid in self.grid.get((tx, ty), ()):
                    if pid not in seen:
                        seen.add(pid)
                        ring, bb, name = self.polys[pid]
                        if bbox_intersects(bb, b):
                            out.append((ring, bb, name))
        return out


class PointIndex:
    def __init__(self, cell: float = 100.0) -> None:
        self.cell = cell
        self.pts: List[Tuple[float, float, str]] = []
        self.grid: Dict[Tuple[int, int], List[int]] = defaultdict(list)

    def add(self, x: float, y: float, label: str = "") -> None:
        pid = len(self.pts)
        self.pts.append((x, y, label))
        cx = int(math.floor(x / self.cell))
        cy = int(math.floor(y / self.cell))
        self.grid[(cx, cy)].append(pid)

    def any_within(self, x: float, y: float, r: float) -> bool:
        rc = max(1, int(math.ceil(r / self.cell)))
        cx0 = int(math.floor(x / self.cell))
        cy0 = int(math.floor(y / self.cell))
        r2 = r * r
        for dx in range(-rc, rc + 1):
            for dy in range(-rc, rc + 1):
                for pid in self.grid.get((cx0 + dx, cy0 + dy), ()):
                    px, py, _ = self.pts[pid]
                    if (px - x) ** 2 + (py - y) ** 2 <= r2:
                        return True
        return False


def build_adj(n_nodes: int, edge_u: np.ndarray, edge_v: np.ndarray, edge_d: np.ndarray) -> List[List[Tuple[int, float]]]:
    adj: List[List[Tuple[int, float]]] = [[] for _ in range(n_nodes)]
    for i in range(len(edge_u)):
        u = int(edge_u[i])
        v = int(edge_v[i])
        d = float(edge_d[i])
        adj[u].append((v, d))
        adj[v].append((u, d))
    return adj


def multi_source_dijkstra(n_nodes: int, adj: List[List[Tuple[int, float]]], sources: Sequence[int]) -> np.ndarray:
    dist = np.full(n_nodes, np.inf, dtype=np.float32)
    pq: List[Tuple[float, int]] = []
    for s in sources:
        si = int(s)
        if 0 <= si < n_nodes and dist[si] > 0.0:
            dist[si] = 0.0
            heapq.heappush(pq, (0.0, si))
    while pq:
        d, u = heapq.heappop(pq)
        if d > float(dist[u]):
            continue
        for v, w in adj[u]:
            nd = d + w
            if nd < float(dist[v]):
                dist[v] = nd
                heapq.heappush(pq, (nd, v))
    return dist


def bounded_dijkstra_map(adj: List[List[Tuple[int, float]]], start: int, max_d: float) -> Dict[int, float]:
    dist: Dict[int, float] = {start: 0.0}
    pq: List[Tuple[float, int]] = [(0.0, start)]
    while pq:
        d, u = heapq.heappop(pq)
        if d > dist[u]:
            continue
        if d > max_d:
            break
        for v, w in adj[u]:
            nd = d + w
            if nd <= max_d and nd < dist.get(v, math.inf):
                dist[v] = nd
                heapq.heappush(pq, (nd, v))
    return dist


def shortest_path_between(
    adj: List[List[Tuple[int, float]]],
    start: int,
    goal: int,
    max_d: float,
    early_stop_lt: float = 0.0,
) -> Tuple[float, Optional[List[int]]]:
    """Exact bounded Dijkstra from start to goal. Returns (dist, node_path) or (inf, None)."""
    dist: Dict[int, float] = {start: 0.0}
    parent: Dict[int, int] = {}
    pq: List[Tuple[float, int]] = [(0.0, start)]
    while pq:
        d, u = heapq.heappop(pq)
        if d > dist[u]:
            continue
        if u == goal:
            path = [u]
            while u in parent:
                u = parent[u]
                path.append(u)
            path.reverse()
            return d, path
        if d > max_d:
            return math.inf, None
        for v, w in adj[u]:
            nd = d + w
            if nd <= max_d and nd < dist.get(v, math.inf):
                dist[v] = nd
                parent[v] = u
                heapq.heappush(pq, (nd, v))
    return math.inf, None


def bounded_dijkstra_dist_only(
    adj: List[List[Tuple[int, float]]],
    start: int,
    goal: int,
    max_d: float,
) -> float:
    dist: Dict[int, float] = {start: 0.0}
    pq: List[Tuple[float, int]] = [(0.0, start)]
    while pq:
        d, u = heapq.heappop(pq)
        if d > dist[u]:
            continue
        if u == goal:
            return d
        if d > max_d:
            return math.inf
        for v, w in adj[u]:
            nd = d + w
            if nd <= max_d and nd < dist.get(v, math.inf):
                dist[v] = nd
                heapq.heappush(pq, (nd, v))
    return math.inf


def main() -> None:
    t0 = time.time()

    # Load graph arrays
    nodes_xy = np.load(GRAPH_DIR / "nodes_xy.npy")
    edge_u = np.load(GRAPH_DIR / "edge_u.npy")
    edge_v = np.load(GRAPH_DIR / "edge_v.npy")
    edge_d = np.load(GRAPH_DIR / "edge_d.npy")
    edge_cw = np.load(GRAPH_DIR / "edge_cw.npy")
    node_comp = np.load(GRAPH_DIR / "node_comp.npy")
    node_nbhd = np.load(GRAPH_DIR / "node_nbhd.npy")
    node_pop = np.load(GRAPH_DIR / "node_pop.npy")
    node_non_lane = np.load(GRAPH_DIR / "node_non_lane.npy")
    graph_meta = load_json(GRAPH_DIR / "graph_meta.json")

    n_nodes = len(nodes_xy)
    n_edges = len(edge_u)
    xs = nodes_xy[:, 0]
    ys = nodes_xy[:, 1]
    adj = build_adj(n_nodes, edge_u, edge_v, edge_d)
    deg = np.array([len(adj[i]) for i in range(n_nodes)], dtype=np.int32)
    log(f"loaded graph: {n_nodes:,} nodes, {n_edges:,} edges")

    # Precompute destinations and multi-source Dijkstra arrays
    dest = load_json(PROC_DIR / "destinations.json")
    ttc_stops = dest["ttc_stops"]
    ttc_hf_nodes = [s["node"] for s in ttc_stops if s.get("high_freq")]
    school_nodes = [s["node"] for s in dest["schools"]]
    lib_nodes = [s["node"] for s in dest["libraries"]]
    park_nodes = [s["node"] for s in dest["parks_rec"]]

    log("computing citywide multi-source Dijkstra arrays (ttc_hf, school, library, park) ...")
    d_ttc_hf = multi_source_dijkstra(n_nodes, adj, ttc_hf_nodes)
    d_school = multi_source_dijkstra(n_nodes, adj, school_nodes)
    d_lib = multi_source_dijkstra(n_nodes, adj, lib_nodes)
    d_park = multi_source_dijkstra(n_nodes, adj, park_nodes)

    # Load spatial layers for check_barriers()
    log("building spatial indices for barrier & false-positive guards ...")
    tcl = load_json(LAYERS_DIR / "centreline_edges.json")
    exp_idx = SegIndex(200.0)
    river_idx = SegIndex(200.0)
    street_idx = SegIndex(120.0)
    crossable_idx = SegIndex(120.0)
    arterial_idx = SegIndex(150.0)
    for e in tcl:
        pts = e["pts"]
        cls = (e.get("cls") or "").strip()
        cls_l = cls.lower()
        name = (e.get("name") or "").strip()
        if e.get("is_exp"):
            exp_idx.add_polyline(pts, cls, name)
        elif e.get("is_river"):
            river_idx.add_polyline(pts, cls, name)
        else:
            street_idx.add_polyline(pts, cls, name)
            if cls_l in CROSSABLE_CLASSES:
                crossable_idx.add_polyline(pts, cls, name)
            elif cls_l in ARTERIAL_CLASSES:
                arterial_idx.add_polyline(pts, cls, name)

    rail_raw = load_json(LAYERS_DIR / "railways.json")
    rail_idx = SegIndex(200.0)
    for r in rail_raw:
        if r.get("active"):
            rail_idx.add_polyline(r["pts"], "rail", r.get("desc", "Rail Track"))

    cw_idx = SegIndex(80.0)
    for i in range(n_edges):
        if edge_cw[i]:
            u = int(edge_u[i])
            v = int(edge_v[i])
            cw_idx.add_polyline([[float(xs[u]), float(ys[u])], [float(xs[v]), float(ys[v])]], "cw", "crosswalk")

    water_raw = load_json(LAYERS_DIR / "waterbodies.json")
    water_idx = PolyIndex(300.0)
    water_idx.reset_large()
    for w in water_raw:
        for ring in w.get("rings", []):
            water_idx.add_ring(ring, w.get("name", ""))

    gs_raw = load_json(LAYERS_DIR / "green_spaces.json")
    park_idx = PolyIndex(250.0)
    park_idx.reset_large()
    for g in gs_raw:
        for ring in g.get("rings", []):
            park_idx.add_ring(ring, g.get("name", ""))

    school_pt_idx = PointIndex(100.0)
    for s in dest["schools"]:
        school_pt_idx.add(float(s["x"]), float(s["y"]), s["name"])

    apt_raw = load_json(LAYERS_DIR / "apartment_buildings.json")
    apt_pt_idx = PointIndex(100.0)
    for a in apt_raw:
        apt_pt_idx.add(float(a["x"]), float(a["y"]), a["address"])

    ttc_hf_pt_idx = PointIndex(100.0)
    for s in ttc_stops:
        if s.get("high_freq"):
            ttc_hf_pt_idx.add(float(s["x"]), float(s["y"]), s["name"])

    parcel_cache = TileCache(PARCEL_TILES_DIR, max_tiles=450)
    building_cache = TileCache(BUILDING_TILES_DIR, max_tiles=450)

    nbhds = load_json(LAYERS_DIR / "neighbourhoods.json")
    nbhd_name_by_id = {int(nb["id"]): nb["name"] for nb in nbhds}

    def nearest_street_name(x: float, y: float) -> str:
        best_d = 95.0
        best_name = ""
        for ax, ay, bx, by, cls, name in street_idx.query(x, y, x, y, pad=95.0):
            if not name:
                continue
            d = point_to_segment_dist(x, y, ax, ay, bx, by)
            if d < best_d:
                best_d = d
                best_name = name
        return best_name

    def is_arterial_node(u: int) -> bool:
        x, y = float(xs[u]), float(ys[u])
        for ax, ay, bx, by, cls, name in arterial_idx.query(x, y, x, y, pad=18.0):
            if point_to_segment_dist(x, y, ax, ay, bx, by) <= 18.0:
                return True
        return False

    def touches_park_or_school(ax: float, ay: float, bx: float, by: float, pad: float = 65.0) -> bool:
        mx, my = 0.5 * (ax + bx), 0.5 * (ay + by)
        if school_pt_idx.any_within(mx, my, pad) or school_pt_idx.any_within(ax, ay, pad) or school_pt_idx.any_within(bx, by, pad):
            return True
        bb = (min(ax, bx), min(ay, by), max(ax, bx), max(ay, by))
        for ring, rbb, name in park_idx.query(bb, pad=pad):
            if point_in_ring(ax, ay, ring) or point_in_ring(bx, by, ring) or point_in_ring(mx, my, ring):
                return True
            # Quick distance to ring bbox
            if bbox_intersects(rbb, bb, pad=12.0):
                return True
        return False

    def check_barriers(u: int, v: int, gap_m: float) -> Optional[str]:
        """Apply all 9 physical & false-positive guards. Returns barrier_type or None to reject."""
        # Guard 1: Non-laneway endpoints only
        if node_non_lane[u] == 0 or node_non_lane[v] == 0:
            return None

        ax, ay = float(xs[u]), float(ys[u])
        bx, by = float(xs[v]), float(ys[v])
        mx, my = 0.5 * (ax + bx), 0.5 * (ay + by)
        seg_bb = (min(ax, bx), min(ay, by), max(ax, bx), max(ay, by))

        # Guard 2: Expressway hard reject (intersect or within 18.0 m)
        for sx1, sy1, sx2, sy2, cls, name in exp_idx.query(ax, ay, bx, by, pad=18.0):
            if segment_to_segment_dist(ax, ay, bx, by, sx1, sy1, sx2, sy2) <= 18.0:
                return None

        # Check active rail crossing
        crosses_rail = False
        for sx1, sy1, sx2, sy2, cls, name in rail_idx.query(ax, ay, bx, by, pad=5.0):
            if segments_intersect(ax, ay, bx, by, sx1, sy1, sx2, sy2):
                crosses_rail = True
                break

        # Check river/waterbody crossing
        crosses_water = False
        for sx1, sy1, sx2, sy2, cls, name in river_idx.query(ax, ay, bx, by, pad=5.0):
            if segments_intersect(ax, ay, bx, by, sx1, sy1, sx2, sy2):
                crosses_water = True
                break
        if not crosses_water:
            for ring, rbb, name in water_idx.query(seg_bb, pad=4.0):
                if segment_intersects_ring(ax, ay, bx, by, ring, check_inside=True):
                    crosses_water = True
                    break

        # Guard 3: Building footprint hard reject (shrunk inward 0.5 m)
        for bld in building_cache.query_bbox(seg_bb, pad=1.0):
            ring = bld.get("r")
            if not ring or len(ring) < 4:
                continue
            sring = shrink_ring(ring, 0.5)
            if segment_intersects_ring(ax, ay, bx, by, sring, check_inside=True):
                return None

        # Guard 4: Existing crosswalk reject (within 35 m) for non-rail, non-water
        if not crosses_rail and not crosses_water:
            for sx1, sy1, sx2, sy2, cls, name in cw_idx.query(ax, ay, bx, by, pad=35.0):
                if segment_to_segment_dist(ax, ay, bx, by, sx1, sy1, sx2, sy2) <= 35.0:
                    return None

        # Guard 5: Crossable local/collector/access street reject (non-rail, non-water)
        if not crosses_rail and not crosses_water:
            for sx1, sy1, sx2, sy2, cls, name in crossable_idx.query(ax, ay, bx, by, pad=2.0):
                if segments_intersect(ax, ay, bx, by, sx1, sy1, sx2, sy2):
                    return None

        # Check arterial crossing
        crosses_arterial = False
        for sx1, sy1, sx2, sy2, cls, name in arterial_idx.query(ax, ay, bx, by, pad=2.0):
            if segments_intersect(ax, ay, bx, by, sx1, sy1, sx2, sy2):
                crosses_arterial = True
                break

        # Guard 6: Parallel arterial/corridor reject (no physical barrier, deg >= 2)
        if not crosses_rail and not crosses_water and deg[u] >= 2 and deg[v] >= 2:
            gx = (bx - ax) / max(gap_m, 1e-6)
            gy = (by - ay) / max(gap_m, 1e-6)
            for sx1, sy1, sx2, sy2, cls, name in arterial_idx.query(ax, ay, bx, by, pad=20.0):
                if segment_to_segment_dist(ax, ay, bx, by, sx1, sy1, sx2, sy2) <= 16.0:
                    slen = math.hypot(sx2 - sx1, sy2 - sy1)
                    if slen > 1.0:
                        ex = (sx2 - sx1) / slen
                        ey = (sy2 - sy1) / slen
                        if abs(gx * ex + gy * ey) < 0.45:
                            return None

        # Guard 7: Arterial median reject (both endpoints active arterial nodes)
        if not crosses_rail and not crosses_water and deg[u] >= 2 and deg[v] >= 2:
            if is_arterial_node(u) and is_arterial_node(v):
                return None

        # Determine physical barrier classification
        if crosses_rail:
            return "rail_corridor"
        if crosses_water:
            return "water_ravine"

        has_park_school = touches_park_or_school(ax, ay, bx, by, pad=65.0)
        if has_park_school:
            return "park_school"

        # Parcel boundary count check
        parcels_hit = []
        for p in parcel_cache.query_bbox(seg_bb, pad=1.0):
            ring = p.get("r")
            if not ring or len(ring) < 4:
                continue
            if segment_intersects_ring(ax, ay, bx, by, ring, check_inside=False):
                parcels_hit.append(p)

        if crosses_arterial:
            if len(parcels_hit) >= 1:
                return "sidewalk_arterial"
            return None

        if len(parcels_hit) >= 1:
            # Guard 8: Private residential backyard guard
            small_cnt = sum(1 for p in parcels_hit if float(p.get("a") or 0.0) < 1200.0)
            large_cnt = len(parcels_hit) - small_cnt
            if small_cnt >= 2 and large_cnt == 0:
                if (
                    not apt_pt_idx.any_within(mx, my, 55.0)
                    and not ttc_hf_pt_idx.any_within(mx, my, 80.0)
                    and not touches_park_or_school(ax, ay, bx, by, pad=65.0)
                ):
                    return None
            return "fence_lot"

        # Guard 9: Must have a physical barrier
        return None

    # Candidate discovery over main connected component, non-laneway nodes
    log(f"scanning candidate pairs ({MIN_GAP_M}..{MAX_GAP_M} m, detour >= {MIN_DETOUR_M} m, ratio >= {MIN_DETOUR_RATIO}) ...")
    main_nodes = np.where((node_comp == 0) & (node_non_lane == 1))[0]
    cell_size = MAX_GAP_M
    node_grid: Dict[Tuple[int, int], List[int]] = defaultdict(list)
    for idx in main_nodes:
        i = int(idx)
        cx = int(math.floor(float(xs[i]) / cell_size))
        cy = int(math.floor(float(ys[i]) / cell_size))
        node_grid[(cx, cy)].append(i)

    # Pre-filter candidate pairs with Euclidean/gap bounds + dead-end/low-deg preference
    min_g2 = MIN_GAP_M * MIN_GAP_M
    max_g2 = MAX_GAP_M * MAX_GAP_M
    raw_cands: List[Tuple[float, int, int, float, str]] = []
    # To keep exact Dijkstra super fast across 60k+ nodes, prioritize nodes with degree <= 2 or nearby population
    # while still scanning all main-component non-laneway nodes via grid neighbors.
    checked_pairs = 0
    for idx in main_nodes:
        u = int(idx)
        ux, uy = float(xs[u]), float(ys[u])
        cx = int(math.floor(ux / cell_size))
        cy = int(math.floor(uy / cell_size))
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for v in node_grid.get((cx + dx, cy + dy), ()):
                    if v <= u:
                        continue
                    ddx = float(xs[v]) - ux
                    ddy = float(ys[v]) - uy
                    d2 = ddx * ddx + ddy * ddy
                    if d2 < min_g2 or d2 > max_g2:
                        continue
                    # Fast reject: if they share a 1-hop or 2-hop neighbor, detour is definitely < 300 m
                    # Only check if both degrees are small OR check exact short path
                    if d2 < 2500.0 and deg[u] >= 3 and deg[v] >= 3:
                        # Quick check for direct edge
                        is_adj = False
                        for nb, _ in adj[u]:
                            if nb == v:
                                is_adj = True
                                break
                        if is_adj:
                            continue
                    gap_m = math.sqrt(d2)
                    min_det_req = max(MIN_DETOUR_M, gap_m * MIN_DETOUR_RATIO)
                    # Ultra-fast check: if a short path < min_det_req exists, skip before touching parcel/building tiles
                    # Bound Dijkstra at min_det_req! If it reaches v under min_det_req, detour ratio fails immediately.
                    short_d = bounded_dijkstra_dist_only(adj, u, v, min_det_req - 0.1)
                    checked_pairs += 1
                    if short_d < min_det_req:
                        continue
                    # Now run full barrier & false-positive checks
                    btype = check_barriers(u, v, gap_m)
                    if btype is None:
                        continue
                    # Exact detour up to 4500 m
                    det_d = bounded_dijkstra_dist_only(adj, u, v, MAX_DETOUR_SEARCH_M)
                    if not math.isfinite(det_d):
                        continue
                    ratio = det_d / gap_m
                    if btype == "sidewalk_arterial":
                        if det_d < ARTERIAL_MIN_DETOUR_M or ratio < ARTERIAL_MIN_RATIO:
                            continue
                    else:
                        if det_d < MIN_DETOUR_M or ratio < MIN_DETOUR_RATIO:
                            continue
                    # Rough priority score for clustering
                    quick_score = math.log1p(ratio) * 20.0 + TYPE_BONUS.get(btype, 0.0) + (10.0 if gap_m <= 60.0 else 0.0)
                    raw_cands.append((quick_score, u, v, gap_m, det_d, ratio, btype))
        if checked_pairs > 0 and u % 10000 == 0 and len(raw_cands) > 0:
            log(f"  progress node {u:,}, checked={checked_pairs:,}, survivors={len(raw_cands):,}")

    log(f"raw guard-passing candidates: {len(raw_cands):,} (from {checked_pairs:,} Dijkstra checks in {time.time() - t0:.1f}s)")

    # Cluster deduplication (135.0 m radius), keeping highest-scoring crossing per barrier corridor
    raw_cands.sort(key=lambda t: -t[0])
    clustered: List[Tuple[float, int, int, float, float, float, str]] = []
    cluster_pts: List[Tuple[float, float]] = []
    cl_r2 = CLUSTER_RADIUS_M * CLUSTER_RADIUS_M
    for item in raw_cands:
        _, u, v, gap_m, det_d, ratio, btype = item
        mx = 0.5 * (float(xs[u]) + float(xs[v]))
        my = 0.5 * (float(ys[u]) + float(ys[v]))
        too_close = False
        for px, py in cluster_pts:
            if (px - mx) ** 2 + (py - my) ** 2 <= cl_r2:
                too_close = True
                break
        if too_close:
            continue
        clustered.append(item)
        cluster_pts.append((mx, my))
        if len(clustered) >= TOP_IMPACT_CANDIDATES:
            break

    log(f"clustered candidates for impact simulation: {len(clustered):,}")

    # Build quick lookup from node -> destinations
    ttc_by_node: Dict[int, List[dict]] = defaultdict(list)
    for s in ttc_stops:
        ttc_by_node[s["node"]].append(s)
    sch_by_node: Dict[int, List[dict]] = defaultdict(list)
    for s in dest["schools"]:
        sch_by_node[s["node"]].append(s)
    lib_by_node: Dict[int, List[dict]] = defaultdict(list)
    for s in dest["libraries"]:
        lib_by_node[s["node"]].append(s)
    pk_by_node: Dict[int, List[dict]] = defaultdict(list)
    for s in dest["parks_rec"]:
        pk_by_node[s["node"]].append(s)

    # Exact triangle-identity impact simulation (950 m local Dijkstra)
    scored = []
    for _, u, v, gap_m, det_d, ratio, btype in clustered:
        du = bounded_dijkstra_map(adj, u, IMPACT_LOCAL_RADIUS_M)
        dv = bounded_dijkstra_map(adj, v, IMPACT_LOCAL_RADIUS_M)
        touched = set(du.keys()) | set(dv.keys())

        ttc_u = float(d_ttc_hf[u])
        ttc_v = float(d_ttc_hf[v])
        sch_u = float(d_school[u])
        sch_v = float(d_school[v])
        lib_u = float(d_lib[u])
        lib_v = float(d_lib[v])
        pk_u = float(d_park[u])
        pk_v = float(d_park[v])

        res_within_10 = 0.0
        ttc_res_min = 0.0
        sch_res_min = 0.0
        lib_res_min = 0.0
        pk_res_min = 0.0

        n_ttc_new = 0
        n_sch_new = 0
        n_lib_new = 0
        n_pk_new = 0

        for n in touched:
            pop = float(node_pop[n])
            dun = du.get(n, math.inf)
            dvn = dv.get(n, math.inf)
            if min(dun, dvn) <= 750.0:
                res_within_10 += pop
            if pop > 0.0:
                # TTC HF
                old_t = float(d_ttc_hf[n])
                new_t = min(old_t, dun + gap_m + ttc_v, dvn + gap_m + ttc_u)
                if math.isfinite(old_t) and math.isfinite(new_t):
                    gt = old_t - new_t
                    if gt > 30.0:
                        ttc_res_min += pop * (gt / WALK_M_PER_MIN)
                # School
                old_s = float(d_school[n])
                new_s = min(old_s, dun + gap_m + sch_v, dvn + gap_m + sch_u)
                if math.isfinite(old_s) and math.isfinite(new_s):
                    gs = old_s - new_s
                    if gs > 30.0:
                        sch_res_min += pop * (gs / WALK_M_PER_MIN)
                # Library
                old_l = float(d_lib[n])
                new_l = min(old_l, dun + gap_m + lib_v, dvn + gap_m + lib_u)
                if math.isfinite(old_l) and math.isfinite(new_l):
                    gl = old_l - new_l
                    if gl > 30.0:
                        lib_res_min += pop * (gl / WALK_M_PER_MIN)
                # Park
                old_p = float(d_park[n])
                new_p = min(old_p, dun + gap_m + pk_v, dvn + gap_m + pk_u)
                if math.isfinite(old_p) and math.isfinite(new_p):
                    gp = old_p - new_p
                    if gp > 30.0:
                        pk_res_min += pop * (gp / WALK_M_PER_MIN)

            # Newly unlocked destinations within 10-min walk (750 m) from midpoint/u/v
            # Compare pre-shortcut min(du, dv) vs post-shortcut via gap
            if dun <= 750.0 and dvn > 750.0 and (dun + gap_m) <= 750.0:
                pass
            # Direct count: destination nodes at n newly reachable from u or v within 750 m
            if (dun > 750.0 and (dvn + gap_m) <= 750.0) or (dvn > 750.0 and (dun + gap_m) <= 750.0):
                n_ttc_new += len(ttc_by_node.get(n, ()))
                n_sch_new += len(sch_by_node.get(n, ()))
                n_lib_new += len(lib_by_node.get(n, ()))
                n_pk_new += len(pk_by_node.get(n, ()))

        daily_res_min = (
            ttc_res_min * 0.45
            + sch_res_min * 0.15
            + lib_res_min * 0.10
            + pk_res_min * 0.20
        )

        gap_focus_mult = 1.0 if gap_m <= 60.0 else 0.80
        raw_score = (
            math.log1p(daily_res_min) * 28.0
            + math.log1p(max(0.0, ratio - 4.0)) * 22.0
            + math.log1p(res_within_10) * 8.0
            + min(18.0, n_ttc_new * 2.5 + n_sch_new * 6.0 + n_lib_new * 5.0 + n_pk_new * 2.5)
            + TYPE_BONUS.get(btype, 0.0)
        ) * gap_focus_mult

        scored.append({
            "u": u,
            "v": v,
            "gap_m": round(gap_m, 1),
            "detour_m": round(det_d, 1),
            "detour_ratio": round(ratio, 1),
            "barrier_type": btype,
            "res_within_10": int(round(res_within_10)),
            "daily_res_min": int(round(daily_res_min)),
            "raw_score": raw_score,
            "n_new_total": n_ttc_new + n_sch_new + n_lib_new + n_pk_new,
        })

    scored.sort(key=lambda r: -r["raw_score"])

    # Live OpenStreetMap API 0.6 dual-verification
    auditor = OsmAuditor(PROC_DIR / "osm_audit_cache.json", min_interval_s=0.14)
    verified = []
    audited = 0
    rejected = 0
    log(f"running OSM API 0.6 dual-verification (targeting {TOP_N_GAPS} verified gaps) ...")
    for cand in scored[:TOP_OSM_AUDIT_MAX]:
        u, v = cand["u"], cand["v"]
        a_lat, a_lon = xy_to_ll(float(xs[u]), float(ys[u]))
        b_lat, b_lon = xy_to_ll(float(xs[v]), float(ys[v]))
        verdict = auditor.audit_candidate(a_lat, a_lon, b_lat, b_lon, cand["detour_m"], cand["barrier_type"])
        audited += 1
        if verdict.get("rejected"):
            rejected += 1
            log(f"  OSM REJECT #{audited}: {verdict.get('reason')} ({cand['barrier_type']}, {cand['gap_m']}m)")
            continue
        cand["osm_status"] = verdict.get("status", "verified")
        cand["osm_reason"] = verdict.get("reason", "osm_verified")
        verified.append(cand)
        if len(verified) >= TOP_N_GAPS:
            break
    auditor.save_cache()
    log(f"OSM audit complete: {audited} audited, {rejected} false alarms rejected, {len(verified)} verified kept")

    # Normalize composite scores linearly to 48..98
    if verified:
        s_min = min(c["raw_score"] for c in verified)
        s_max = max(c["raw_score"] for c in verified)
        span = max(s_max - s_min, 1e-6)
        for c in verified:
            c["score"] = round(48.0 + 50.0 * (c["raw_score"] - s_min) / span, 1)

    # Enrich each verified gap with exact detour route, isochrones, and unlocked destinations
    ranked_gaps = []
    overview_gaps = []
    nbhds_used: Set[str] = set()
    all_reached_nodes_10: Set[int] = set()

    for rank_idx, cand in enumerate(verified, start=1):
        u, v = cand["u"], cand["v"]
        ux, uy = float(xs[u]), float(ys[u])
        vx, vy = float(xs[v]), float(ys[v])
        a_lat, a_lon = xy_to_ll(ux, uy)
        b_lat, b_lon = xy_to_ll(vx, vy)
        st_a = nearest_street_name(ux, uy) or "Pedestrian Path"
        st_b = nearest_street_name(vx, vy) or "Pedestrian Path"
        if st_a == st_b:
            title = f"{st_a} Connector"
        else:
            title = f"{st_a} to {st_b}"

        nb_id = int(node_nbhd[u]) if node_nbhd[u] >= 0 else int(node_nbhd[v])
        nb_name = nbhd_name_by_id.get(nb_id, "Toronto")
        nbhds_used.add(nb_name)

        # Detour route
        det_d, path_nodes = shortest_path_between(adj, u, v, MAX_DETOUR_SEARCH_M)
        if path_nodes:
            route_pts = [[round(float(xs[n]), 1), round(float(ys[n]), 1)] for n in path_nodes]
            route_simp = dp_simplify(route_pts, 1.5)
        else:
            route_simp = [[round(ux, 1), round(uy, 1)], [round(vx, 1), round(vy, 1)]]

        # Before/after 10-min walk-area polygons centered at point_a
        du = bounded_dijkstra_map(adj, u, 750.0)
        dv = bounded_dijkstra_map(adj, v, 750.0)
        for n in du:
            all_reached_nodes_10.add(n)
        for n in dv:
            all_reached_nodes_10.add(n)

        before_pts = [(float(xs[n]), float(ys[n])) for n in du]
        after_dist: Dict[int, float] = dict(du)
        gap_m = cand["gap_m"]
        for n, dvn in dv.items():
            nd = gap_m + dvn
            if nd <= 750.0 and nd < after_dist.get(n, math.inf):
                after_dist[n] = nd
        after_pts = [(float(xs[n]), float(ys[n])) for n in after_dist]

        before_iso = build_walkshed_polygon(ux, uy, before_pts, n_sectors=72, pad_m=28.0)
        after_iso = build_walkshed_polygon(ux, uy, after_pts, n_sectors=72, pad_m=28.0)

        # Unlocked destinations list
        unlocked_dests = []
        counts_cat = {"ttc": 0, "schools": 0, "libraries": 0, "parks": 0}
        for n, d_after in after_dist.items():
            if d_after > 750.0:
                continue
            d_before = du.get(n, math.inf)
            if d_before <= 750.0 and (d_before - d_after) < 60.0:
                continue
            newly = d_before > 750.0
            before_min = round(d_before / WALK_M_PER_MIN, 1) if math.isfinite(d_before) else None
            after_min = round(d_after / WALK_M_PER_MIN, 1)
            saved_min = round((d_before - d_after) / WALK_M_PER_MIN, 1) if math.isfinite(d_before) else None

            for s in ttc_by_node.get(n, ()):
                if newly:
                    counts_cat["ttc"] += 1
                unlocked_dests.append({
                    "category": "ttc",
                    "name": s["name"],
                    "lat": s["lat"],
                    "lon": s["lon"],
                    "x": s["x"],
                    "y": s["y"],
                    "before_min": before_min,
                    "after_min": after_min,
                    "saved_min": saved_min,
                    "newly_unlocked": newly,
                    "high_freq": bool(s.get("high_freq")),
                })
            for s in sch_by_node.get(n, ()):
                if newly:
                    counts_cat["schools"] += 1
                unlocked_dests.append({
                    "category": "school",
                    "name": s["name"],
                    "lat": s["lat"],
                    "lon": s["lon"],
                    "x": s["x"],
                    "y": s["y"],
                    "before_min": before_min,
                    "after_min": after_min,
                    "saved_min": saved_min,
                    "newly_unlocked": newly,
                })
            for s in lib_by_node.get(n, ()):
                if newly:
                    counts_cat["libraries"] += 1
                unlocked_dests.append({
                    "category": "library",
                    "name": s["name"],
                    "lat": s["lat"],
                    "lon": s["lon"],
                    "x": s["x"],
                    "y": s["y"],
                    "before_min": before_min,
                    "after_min": after_min,
                    "saved_min": saved_min,
                    "newly_unlocked": newly,
                })
            for s in pk_by_node.get(n, ()):
                if newly:
                    counts_cat["parks"] += 1
                unlocked_dests.append({
                    "category": "park",
                    "name": s["name"],
                    "lat": s["lat"],
                    "lon": s["lon"],
                    "x": s["x"],
                    "y": s["y"],
                    "before_min": before_min,
                    "after_min": after_min,
                    "saved_min": saved_min,
                    "newly_unlocked": newly,
                })

        # Sort unlocked destinations: newly unlocked first, then largest time saved
        unlocked_dests.sort(key=lambda d: (0 if d["newly_unlocked"] else 1, d["after_min"]))
        unlocked_dests = unlocked_dests[:40]

        btype = cand["barrier_type"]
        is_qw = (gap_m <= 50.0) and (btype not in ("rail_corridor", "water_ravine"))
        walk_min_saved = round((cand["detour_m"] - gap_m) / WALK_M_PER_MIN, 1)
        gid = f"gap-{rank_idx:03d}"

        gap_obj = {
            "id": gid,
            "rank": rank_idx,
            "title": title,
            "point_a": {"lat": round(a_lat, 6), "lon": round(a_lon, 6), "x": round(ux, 1), "y": round(uy, 1), "node": u, "street": st_a},
            "point_b": {"lat": round(b_lat, 6), "lon": round(b_lon, 6), "x": round(vx, 1), "y": round(vy, 1), "node": v, "street": st_b},
            "neighbourhood": nb_name,
            "barrier_type": btype,
            "gap_m": gap_m,
            "detour_m": cand["detour_m"],
            "detour_ratio": cand["detour_ratio"],
            "walk_min_saved": walk_min_saved,
            "score": cand["score"],
            "is_quick_win": is_qw,
            "res_within_10": cand["res_within_10"],
            "daily_res_min": cand["daily_res_min"],
            "unlocked_counts": counts_cat,
            "unlocked_destinations": unlocked_dests,
            "detour_route": route_simp,
            "shortcut_line": [[round(ux, 1), round(uy, 1)], [round(vx, 1), round(vy, 1)]],
            "before_isochrone": before_iso,
            "after_isochrone": after_iso,
            "osm_status": cand.get("osm_status", "verified"),
        }
        ranked_gaps.append(gap_obj)
        overview_gaps.append({
            k: gap_obj[k]
            for k in (
                "id", "rank", "title", "point_a", "point_b", "neighbourhood",
                "barrier_type", "gap_m", "detour_m", "detour_ratio",
                "walk_min_saved", "score", "is_quick_win", "res_within_10",
                "daily_res_min", "unlocked_counts", "osm_status",
            )
        })

    save_json(PROC_DIR / "ranked_gaps.json", ranked_gaps)
    log(f"saved ranked_gaps.json ({len(ranked_gaps)} verified gaps)")

    # Build pre-serialized city_overview.json
    context = load_json(PROC_DIR / "context_layers.json")
    dedup_res_10 = int(round(sum(float(node_pop[n]) for n in all_reached_nodes_10)))
    total_daily_min = sum(g["daily_res_min"] for g in ranked_gaps)
    quick_wins = sum(1 for g in ranked_gaps if g["is_quick_win"])
    ratios = sorted(g["detour_ratio"] for g in ranked_gaps)
    med_ratio = round(ratios[len(ratios) // 2], 1) if ratios else 0.0

    manifest_path = ROOT / "DATA_MANIFEST.json"
    manifest_counts = {}
    if manifest_path.exists():
        manifest_counts = load_json(manifest_path).get("counts", {})

    overview = {
        "summary": {
            "total_gaps": len(ranked_gaps),
            "quick_wins": quick_wins,
            "neighbourhoods_covered": len(nbhds_used),
            "total_neighbourhoods": len(nbhds),
            "median_detour_ratio": med_ratio,
            "total_res_within_10": dedup_res_10,
            "total_daily_res_min": total_daily_min,
            "nodes": graph_meta["nodes"],
            "edges": graph_meta["edges"],
            "parcels": manifest_counts.get("parcels", 0),
            "buildings": manifest_counts.get("buildings", 0),
            "total_pop_2021": graph_meta["total_pop_2021"],
            "osm_audited": audited,
            "osm_rejected": rejected,
        },
        "layers": {
            "waterbodies": context.get("waterbodies", []),
            "rivers": context.get("rivers", []),
            "expressways": context.get("expressways", []),
            "rail": context.get("rail", []),
            "rapid_lines": context.get("rapid_lines", []),
            "parks": context.get("parks", []),
        },
        "neighbourhoods": context.get("neighbourhoods", []),
        "gaps": overview_gaps,
    }
    save_json(PROC_DIR / "city_overview.json", overview)
    log(
        f"saved city_overview.json: {len(ranked_gaps)} gaps, {quick_wins} quick wins, "
        f"median ratio={med_ratio}x, dedup_res_10={dedup_res_10:,}, "
        f"daily_res_min={total_daily_min:,} ({time.time() - t0:.1f}s)"
    )


if __name__ == "__main__":
    main()
