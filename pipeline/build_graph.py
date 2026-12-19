#!/usr/bin/env python3
"""Build walkable NumPy graph, two-tier population model, destinations, and context layers.

Pure Python 3 stdlib + numpy only.
"""
from __future__ import annotations

import json
import math
import os
import sys
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from geo_utils import (
    LAT0,
    LON0,
    M_PER_DEG_LAT,
    M_PER_DEG_LON,
    WALK_SPEED_MPS,
    bbox_of_pts,
    dp_simplify,
    dp_simplify_ring,
    point_in_ring,
    xy_to_ll,
)

ROOT = Path(__file__).resolve().parent.parent
PROC_DIR = ROOT / "data" / "processed"
LAYERS_DIR = PROC_DIR / "layers"
GRAPH_DIR = PROC_DIR / "graph"


def log(msg: str) -> None:
    print(f"[graph] {msg}", flush=True)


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


class UnionFind:
    def __init__(self, n: int) -> None:
        self.parent = list(range(n))
        self.rank = [0] * n

    def find(self, x: int) -> int:
        p = self.parent
        while p[x] != x:
            p[x] = p[p[x]]
            x = p[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        if self.rank[ra] < self.rank[rb]:
            ra, rb = rb, ra
        self.parent[rb] = ra
        if self.rank[ra] == self.rank[rb]:
            self.rank[ra] += 1


def res_weight_for_road_type(rt: str) -> float:
    s = (rt or "").lower()
    if "laneway" in s:
        return 0.0
    if "expressway" in s or "highway" in s or "ramp" in s:
        return 0.0
    if "major arterial" in s:
        return 0.25
    if "minor arterial" in s:
        return 0.45
    if "collector" in s:
        return 0.75
    if "local" in s:
        return 1.0
    if "walkway" in s:
        return 0.20
    if "pathway" in s:
        return 0.10
    if "trail" in s:
        return 0.05
    return 0.50


def build_point_grid(xs: np.ndarray, ys: np.ndarray, cell: float) -> Dict[Tuple[int, int], List[int]]:
    grid: Dict[Tuple[int, int], List[int]] = defaultdict(list)
    for i in range(len(xs)):
        cx = int(math.floor(float(xs[i]) / cell))
        cy = int(math.floor(float(ys[i]) / cell))
        grid[(cx, cy)].append(i)
    return grid


def nearest_node_in_grid(
    x: float,
    y: float,
    xs: np.ndarray,
    ys: np.ndarray,
    grid: Dict[Tuple[int, int], List[int]],
    cell: float,
    max_dist: float,
    allowed_mask: Optional[np.ndarray] = None,
) -> Tuple[int, float]:
    r_cells = max(1, int(math.ceil(max_dist / cell)))
    cx0 = int(math.floor(x / cell))
    cy0 = int(math.floor(y / cell))
    best_i = -1
    best_d2 = max_dist * max_dist
    for r in range(0, min(r_cells + 1, 6)):
        for dx in range(-r, r + 1):
            for dy in range(-r, r + 1):
                if r > 0 and max(abs(dx), abs(dy)) != r:
                    continue
                bucket = grid.get((cx0 + dx, cy0 + dy))
                if not bucket:
                    continue
                for i in bucket:
                    if allowed_mask is not None and not allowed_mask[i]:
                        continue
                    ddx = float(xs[i]) - x
                    ddy = float(ys[i]) - y
                    d2 = ddx * ddx + ddy * ddy
                    if d2 < best_d2:
                        best_d2 = d2
                        best_i = i
        if best_i != -1 and (r * cell) > math.sqrt(best_d2) + cell:
            break
    if best_i == -1:
        return -1, math.inf
    return best_i, math.sqrt(best_d2)


def main() -> None:
    t0 = time.time()
    GRAPH_DIR.mkdir(parents=True, exist_ok=True)

    ped_edges = load_json(LAYERS_DIR / "pedestrian_edges.json")
    log(f"loaded {len(ped_edges):,} pedestrian edges")

    # Pass 1: snap vertices to 0.1 m decimetres
    dm_to_id: Dict[Tuple[int, int], int] = {}
    raw_xs: List[float] = []
    raw_ys: List[float] = []
    raw_edges: List[Tuple[int, int, float, int, int, float]] = []  # u, v, d, is_lane, cw, res_w

    def get_dm_node(px: float, py: float) -> int:
        key = (int(round(px * 10.0)), int(round(py * 10.0)))
        nid = dm_to_id.get(key)
        if nid is None:
            nid = len(raw_xs)
            dm_to_id[key] = nid
            raw_xs.append(key[0] / 10.0)
            raw_ys.append(key[1] / 10.0)
        return nid

    for e in ped_edges:
        pts = e.get("pts")
        if not pts or len(pts) < 2:
            continue
        u = get_dm_node(pts[0][0], pts[0][1])
        v = get_dm_node(pts[-1][0], pts[-1][1])
        if u == v:
            continue
        d = float(e.get("d") or 0.0)
        if d < 0.2:
            continue
        is_lane = 1 if e.get("lane") else 0
        cw = 1 if e.get("cw") else 0
        rw = 0.0 if is_lane else res_weight_for_road_type(e.get("rt", ""))
        raw_edges.append((u, v, d, is_lane, cw, rw))

    n_raw = len(raw_xs)
    log(f"pass 1 (0.1 m snap): {n_raw:,} nodes, {len(raw_edges):,} edges")

    # Pass 2: 2.0 m spatial-grid endpoint weld (2.5 m cell)
    weld_cell = 2.5
    weld_dist2 = 2.0 * 2.0
    grid2: Dict[Tuple[int, int], List[int]] = defaultdict(list)
    for i in range(n_raw):
        cx = int(math.floor(raw_xs[i] / weld_cell))
        cy = int(math.floor(raw_ys[i] / weld_cell))
        grid2[(cx, cy)].append(i)

    uf = UnionFind(n_raw)
    welds = 0
    for i in range(n_raw):
        xi, yi = raw_xs[i], raw_ys[i]
        cx = int(math.floor(xi / weld_cell))
        cy = int(math.floor(yi / weld_cell))
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for j in grid2.get((cx + dx, cy + dy), ()):
                    if j <= i:
                        continue
                    ddx = raw_xs[j] - xi
                    ddy = raw_ys[j] - yi
                    if ddx * ddx + ddy * ddy <= weld_dist2:
                        if uf.find(i) != uf.find(j):
                            uf.union(i, j)
                            welds += 1

    # Re-index welded nodes densely
    root_to_new: Dict[int, int] = {}
    sum_x: List[float] = []
    sum_y: List[float] = []
    cnt_xy: List[int] = []
    for i in range(n_raw):
        r = uf.find(i)
        ni = root_to_new.get(r)
        if ni is None:
            ni = len(sum_x)
            root_to_new[r] = ni
            sum_x.append(raw_xs[i])
            sum_y.append(raw_ys[i])
            cnt_xy.append(1)
        else:
            sum_x[ni] += raw_xs[i]
            sum_y[ni] += raw_ys[i]
            cnt_xy[ni] += 1

    n_nodes = len(sum_x)
    nodes_xy = np.empty((n_nodes, 2), dtype=np.float32)
    for i in range(n_nodes):
        nodes_xy[i, 0] = sum_x[i] / cnt_xy[i]
        nodes_xy[i, 1] = sum_y[i] / cnt_xy[i]

    # Deduplicate parallel edges (keep shortest distance)
    edge_map: Dict[Tuple[int, int], Tuple[float, int, int, float]] = {}
    for u0, v0, d, is_lane, cw, rw in raw_edges:
        u = root_to_new[uf.find(u0)]
        v = root_to_new[uf.find(v0)]
        if u == v:
            continue
        if u > v:
            u, v = v, u
        prev = edge_map.get((u, v))
        if prev is None:
            edge_map[(u, v)] = (d, is_lane, cw, rw)
        else:
            pd, pl, pcw, prw = prev
            nd = d if d < pd else pd
            nl = min(pl, is_lane)
            ncw = max(pcw, cw)
            nrw = max(prw, rw)
            edge_map[(u, v)] = (nd, nl, ncw, nrw)

    n_edges = len(edge_map)
    edge_u = np.empty(n_edges, dtype=np.int32)
    edge_v = np.empty(n_edges, dtype=np.int32)
    edge_d = np.empty(n_edges, dtype=np.float32)
    edge_is_lane = np.empty(n_edges, dtype=np.uint8)
    edge_cw = np.empty(n_edges, dtype=np.uint8)
    node_res_w = np.zeros(n_nodes, dtype=np.float64)
    node_has_non_lane = np.zeros(n_nodes, dtype=np.uint8)

    adj: List[List[int]] = [[] for _ in range(n_nodes)]
    for idx, ((u, v), (d, is_lane, cw, rw)) in enumerate(edge_map.items()):
        edge_u[idx] = u
        edge_v[idx] = v
        edge_d[idx] = d
        edge_is_lane[idx] = is_lane
        edge_cw[idx] = cw
        adj[u].append(v)
        adj[v].append(u)
        if is_lane == 0:
            node_has_non_lane[u] = 1
            node_has_non_lane[v] = 1
            w = rw * min(d, 200.0)
            node_res_w[u] += w
            node_res_w[v] += w

    n_lane_only = int(np.sum(node_has_non_lane == 0))
    log(f"pass 2 (2.0 m weld, {welds:,} merges): {n_nodes:,} nodes, {n_edges:,} edges ({n_lane_only:,} laneway-only)")

    # Connected components sorted by size descending (0 = largest)
    comp_raw = [-1] * n_nodes
    comp_sizes: List[int] = []
    cid = 0
    for i in range(n_nodes):
        if comp_raw[i] != -1:
            continue
        q = deque([i])
        comp_raw[i] = cid
        sz = 0
        while q:
            u = q.popleft()
            sz += 1
            for v in adj[u]:
                if comp_raw[v] == -1:
                    comp_raw[v] = cid
                    q.append(v)
        comp_sizes.append(sz)
        cid += 1

    order = sorted(range(len(comp_sizes)), key=lambda c: -comp_sizes[c])
    remap = {old: new for new, old in enumerate(order)}
    node_comp = np.array([remap[c] for c in comp_raw], dtype=np.int32)
    log(f"connected components: {len(comp_sizes):,} (main comp size={comp_sizes[order[0]]:,})")

    # Assign nodes to 158 neighbourhoods
    nbhds = load_json(LAYERS_DIR / "neighbourhoods.json")
    node_nbhd = np.full(n_nodes, -1, dtype=np.int16)
    xs = nodes_xy[:, 0]
    ys = nodes_xy[:, 1]
    for nb in nbhds:
        nid = int(nb["id"])
        for ring in nb.get("rings", []):
            bb = bbox_of_pts(ring)
            idxs = np.where((xs >= bb[0]) & (xs <= bb[2]) & (ys >= bb[1]) & (ys <= bb[3]) & (node_nbhd == -1))[0]
            for i in idxs:
                if point_in_ring(float(xs[i]), float(ys[i]), ring):
                    node_nbhd[i] = nid
    matched_nodes = int(np.sum(node_nbhd >= 0))
    log(f"neighbourhood assignment: {matched_nodes:,}/{n_nodes:,} nodes inside {len(nbhds)} neighbourhoods")

    # Build spatial grid for snapping (100 m cell)
    snap_cell = 100.0
    snap_grid = build_point_grid(xs, ys, snap_cell)
    non_lane_bool = node_has_non_lane == 1

    # Two-tier population allocation
    node_pop = np.zeros(n_nodes, dtype=np.float32)
    apts = load_json(LAYERS_DIR / "apartment_buildings.json")
    apt_pop_by_nbhd: Dict[int, float] = defaultdict(float)
    total_apt_pop = 0.0
    total_apt_units = 0
    for apt in apts:
        units = float(apt.get("units") or 0)
        if units <= 0:
            continue
        pop = units * 2.05
        ni, _ = nearest_node_in_grid(float(apt["x"]), float(apt["y"]), xs, ys, snap_grid, snap_cell, 300.0, non_lane_bool)
        if ni == -1:
            continue
        node_pop[ni] += pop
        total_apt_pop += pop
        total_apt_units += int(units)
        nb_id = int(node_nbhd[ni])
        if nb_id >= 0:
            apt_pop_by_nbhd[nb_id] += pop

    # Tier 2: remaining 2021 Census pop by street residential weight * min(len, 200 m)
    nbhd_nodes: Dict[int, List[int]] = defaultdict(list)
    for i in range(n_nodes):
        nb_id = int(node_nbhd[i])
        if nb_id >= 0 and node_has_non_lane[i] == 1:
            nbhd_nodes[nb_id].append(i)

    total_census_pop = 0
    total_rem_pop = 0.0
    for nb in nbhds:
        nb_id = int(nb["id"])
        cpop = float(nb.get("pop_2021") or 0)
        total_census_pop += int(cpop)
        rem = max(0.0, cpop - apt_pop_by_nbhd.get(nb_id, 0.0))
        if rem <= 0.0:
            continue
        nodes_in = nbhd_nodes.get(nb_id)
        if not nodes_in:
            continue
        w_sum = sum(node_res_w[i] for i in nodes_in)
        if w_sum <= 1e-6:
            share = rem / len(nodes_in)
            for i in nodes_in:
                node_pop[i] += share
        else:
            for i in nodes_in:
                node_pop[i] += rem * (node_res_w[i] / w_sum)
        total_rem_pop += rem

    total_alloc_pop = float(np.sum(node_pop))
    log(
        f"population allocated: {total_alloc_pop:,.0f} "
        f"(apartments={total_apt_pop:,.0f} from {total_apt_units:,} units, "
        f"census_rem={total_rem_pop:,.0f}, census_2021={total_census_pop:,})"
    )

    # Save graph arrays
    np.save(GRAPH_DIR / "nodes_xy.npy", nodes_xy)
    np.save(GRAPH_DIR / "edge_u.npy", edge_u)
    np.save(GRAPH_DIR / "edge_v.npy", edge_v)
    np.save(GRAPH_DIR / "edge_d.npy", edge_d)
    np.save(GRAPH_DIR / "edge_is_lane.npy", edge_is_lane)
    np.save(GRAPH_DIR / "edge_cw.npy", edge_cw)
    np.save(GRAPH_DIR / "node_comp.npy", node_comp)
    np.save(GRAPH_DIR / "node_nbhd.npy", node_nbhd)
    np.save(GRAPH_DIR / "node_pop.npy", node_pop)
    np.save(GRAPH_DIR / "node_non_lane.npy", node_has_non_lane)

    graph_meta = {
        "nodes": int(n_nodes),
        "edges": int(n_edges),
        "laneway_only_nodes": int(n_lane_only),
        "components": int(len(comp_sizes)),
        "main_component_nodes": int(comp_sizes[order[0]]),
        "neighbourhoods": int(len(nbhds)),
        "total_pop_2021": int(total_census_pop),
        "total_allocated_pop": round(total_alloc_pop, 1),
        "apartment_units": int(total_apt_units),
        "apartment_buildings_geocoded": len(apts),
        "projection": {
            "LAT0": LAT0,
            "LON0": LON0,
            "M_PER_DEG_LAT": M_PER_DEG_LAT,
            "M_PER_DEG_LON": M_PER_DEG_LON,
            "WALK_SPEED_MPS": WALK_SPEED_MPS,
        },
    }
    save_json(GRAPH_DIR / "graph_meta.json", graph_meta, compact=False)

    # Snap destinations to nearest walkable graph node
    def snap_list(items: List[dict], max_d: float = 350.0) -> List[dict]:
        out = []
        for it in items:
            ni, dist = nearest_node_in_grid(float(it["x"]), float(it["y"]), xs, ys, snap_grid, snap_cell, max_d)
            if ni == -1:
                continue
            rec = dict(it)
            rec["node"] = int(ni)
            rec["snap_m"] = round(dist, 1)
            out.append(rec)
        return out

    ttc_stops = snap_list(load_json(LAYERS_DIR / "ttc_stops.json"), 300.0)
    schools = snap_list(load_json(LAYERS_DIR / "schools.json"), 350.0)
    libraries = snap_list(load_json(LAYERS_DIR / "libraries.json"), 350.0)
    parks_rec = snap_list(load_json(LAYERS_DIR / "parks_rec.json"), 350.0)

    destinations = {
        "ttc_stops": ttc_stops,
        "schools": schools,
        "libraries": libraries,
        "parks_rec": parks_rec,
    }
    save_json(PROC_DIR / "destinations.json", destinations)
    log(
        f"destinations.json: ttc={len(ttc_stops):,}, schools={len(schools):,}, "
        f"libraries={len(libraries):,}, parks_rec={len(parks_rec):,}"
    )

    # Build simplified context_layers.json
    tcl = load_json(LAYERS_DIR / "centreline_edges.json")
    streets = []
    expressways = []
    rivers = []
    for e in tcl:
        pts = dp_simplify(e["pts"], 2.5)
        if len(pts) < 2:
            continue
        if e.get("is_exp"):
            expressways.append({"pts": pts, "name": e.get("name", "")})
        elif e.get("is_river"):
            rivers.append({"pts": pts, "name": e.get("name", "")})
        else:
            streets.append({"pts": pts, "cls": e.get("cls", ""), "name": e.get("name", "")})

    rail_raw = load_json(LAYERS_DIR / "railways.json")
    rail_active = [
        {"pts": dp_simplify(r["pts"], 3.0)}
        for r in rail_raw
        if r.get("active")
    ]

    water_raw = load_json(LAYERS_DIR / "waterbodies.json")
    water_ctx = []
    for w in water_raw:
        rings = [dp_simplify_ring(r, 8.0) for r in w.get("rings", []) if len(r) >= 4]
        if rings:
            water_ctx.append({"rings": rings, "name": w.get("name", "")})

    gs_raw = load_json(LAYERS_DIR / "green_spaces.json")
    parks_ctx = []
    for g in gs_raw:
        rings = [dp_simplify_ring(r, 6.0) for r in g.get("rings", []) if len(r) >= 4]
        if rings:
            parks_ctx.append({"rings": rings, "name": g.get("name", "")})

    ped_paths = [
        {"pts": dp_simplify(e["pts"], 2.0)}
        for e in ped_edges
        if e.get("pts") and len(e["pts"]) >= 2
    ]

    rapid_lines = load_json(LAYERS_DIR / "ttc_rapid_lines.json")

    nbhds_ctx = []
    for nb in nbhds:
        rings = [dp_simplify_ring(r, 15.0) for r in nb.get("rings", []) if len(r) >= 4]
        if not rings:
            continue
        nbhds_ctx.append({
            "id": nb["id"],
            "code": nb["code"],
            "name": nb["name"],
            "pop_2021": nb["pop_2021"],
            "seniors_pct": nb["seniors_pct"],
            "children_pct": nb["children_pct"],
            "walk_share": nb["walk_share"],
            "transit_share": nb["transit_share"],
            "median_income": nb["median_income"],
            "cx": nb["cx"],
            "cy": nb["cy"],
            "ring": rings[0],
        })

    context = {
        "streets": streets,
        "expressways": expressways,
        "rail": rail_active,
        "rivers": rivers,
        "waterbodies": water_ctx,
        "parks": parks_ctx,
        "pedestrian_paths": ped_paths,
        "rapid_lines": rapid_lines,
        "neighbourhoods": nbhds_ctx,
    }
    save_json(PROC_DIR / "context_layers.json", context)
    log(
        f"context_layers.json: streets={len(streets):,}, exp={len(expressways):,}, "
        f"rail={len(rail_active):,}, rivers={len(rivers):,}, water={len(water_ctx):,}, "
        f"parks={len(parks_ctx):,} ({time.time() - t0:.1f}s)"
    )


if __name__ == "__main__":
    main()
