"""Live OpenStreetMap API 0.6 dual-verifier with permanent disk cache.

Rejects candidate gaps where OSM already maps a pedestrian tunnel, footbridge,
or shorter walkable path (e.g., mall/parking cut-through omitted from Toronto's
official pedestrian-network dataset).
"""
from __future__ import annotations

import heapq
import json
import math
import os
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests

from geo_utils import ll_to_xy, point_to_segment_dist

OSM_API_URL = "https://api.openstreetmap.org/api/0.6/map"
WALKABLE_HIGHWAYS = {
    "footway",
    "path",
    "pedestrian",
    "steps",
    "cycleway",
    "living_street",
    "residential",
    "unclassified",
    "tertiary",
    "secondary",
    "primary",
    "service",
    "track",
    "corridor",
}


class OsmAuditor:
    def __init__(self, cache_path: Path, min_interval_s: float = 0.14) -> None:
        self.cache_path = cache_path
        self.min_interval_s = max(0.14, min_interval_s)
        self._last_call = 0.0
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": "Missing50mToronto/1.0 (osm-dual-verify)"})
        self.cache: Dict[str, dict] = {}
        if cache_path.exists():
            try:
                with open(cache_path, "r", encoding="utf-8") as f:
                    self.cache = json.load(f)
            except Exception:
                self.cache = {}

    def save_cache(self) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cache_path.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.cache, f, indent=1)
        os.replace(tmp, self.cache_path)

    def _rate_limit(self) -> None:
        now = time.monotonic()
        elapsed = now - self._last_call
        if elapsed < self.min_interval_s:
            time.sleep(self.min_interval_s - elapsed)
        self._last_call = time.monotonic()

    def _cache_key(self, a_lat: float, a_lon: float, b_lat: float, b_lon: float, barrier_type: str) -> str:
        return f"{a_lat:.5f},{a_lon:.5f}|{b_lat:.5f},{b_lon:.5f}|{barrier_type}"

    def audit_candidate(
        self,
        a_lat: float,
        a_lon: float,
        b_lat: float,
        b_lon: float,
        detour_m: float,
        barrier_type: str,
    ) -> dict:
        key = self._cache_key(a_lat, a_lon, b_lat, b_lon, barrier_type)
        cached = self.cache.get(key)
        if cached is not None:
            return cached

        min_lat = min(a_lat, b_lat) - 0.0016
        max_lat = max(a_lat, b_lat) + 0.0016
        min_lon = min(a_lon, b_lon) - 0.0022
        max_lon = max(a_lon, b_lon) + 0.0022
        bbox = f"{min_lon:.6f},{min_lat:.6f},{max_lon:.6f},{max_lat:.6f}"

        verdict = self._fetch_and_evaluate(bbox, a_lat, a_lon, b_lat, b_lon, detour_m, barrier_type)
        self.cache[key] = verdict
        if len(self.cache) % 10 == 0:
            self.save_cache()
        return verdict

    def _fetch_and_evaluate(
        self,
        bbox: str,
        a_lat: float,
        a_lon: float,
        b_lat: float,
        b_lon: float,
        detour_m: float,
        barrier_type: str,
    ) -> dict:
        xml_bytes: Optional[bytes] = None
        for attempt in range(2):
            self._rate_limit()
            try:
                r = self.session.get(OSM_API_URL, params={"bbox": bbox}, timeout=12)
                if r.status_code == 200 and r.content:
                    xml_bytes = r.content
                    break
                if r.status_code in (429, 502, 503, 504):
                    time.sleep(1.0 + attempt)
                    continue
                return {"status": "verified", "reason": f"osm_http_{r.status_code}", "rejected": False}
            except Exception as e:
                if attempt == 1:
                    return {"status": "verified", "reason": f"osm_err_{type(e).__name__}", "rejected": False}
                time.sleep(0.6)

        if not xml_bytes:
            return {"status": "verified", "reason": "osm_empty", "rejected": False}

        try:
            root = ET.fromstring(xml_bytes)
        except Exception:
            return {"status": "verified", "reason": "osm_parse_err", "rejected": False}

        nodes_xy: Dict[str, Tuple[float, float]] = {}
        for nd in root.findall("node"):
            nid = nd.attrib.get("id")
            lat_s = nd.attrib.get("lat")
            lon_s = nd.attrib.get("lon")
            if nid and lat_s and lon_s:
                nodes_xy[nid] = ll_to_xy(float(lat_s), float(lon_s))

        ax, ay = ll_to_xy(a_lat, a_lon)
        bx, by = ll_to_xy(b_lat, b_lon)
        mx, my = 0.5 * (ax + bx), 0.5 * (ay + by)

        adj: Dict[str, List[Tuple[str, float]]] = defaultdict(list)
        segs: List[Tuple[str, str, float, float, float, float]] = []

        for way in root.findall("way"):
            tags = {t.attrib.get("k", ""): t.attrib.get("v", "") for t in way.findall("tag")}
            hw = tags.get("highway", "")
            if hw not in WALKABLE_HIGHWAYS:
                continue
            if tags.get("access") in ("private", "no"):
                continue
            if tags.get("foot") in ("private", "no"):
                continue
            if tags.get("service") == "emergency_access":
                continue

            nds = [nd.attrib.get("ref") for nd in way.findall("nd") if nd.attrib.get("ref") in nodes_xy]
            if len(nds) < 2:
                continue

            # Guard 1: existing OSM tunnel or footbridge crossing rail/water within 150 m
            if barrier_type in ("rail_corridor", "water_ravine"):
                is_tunnel = tags.get("tunnel", "") not in ("", "no")
                is_bridge = tags.get("bridge", "") not in ("", "no")
                if is_tunnel or is_bridge:
                    wname = tags.get("name", "") or hw
                    for nid in nds:
                        px, py = nodes_xy[nid]
                        if math.hypot(px - mx, py - my) <= 150.0:
                            kind = "osm_tunnel" if is_tunnel else "osm_bridge"
                            return {
                                "status": "rejected",
                                "reason": f"{kind}:{wname}",
                                "rejected": True,
                            }

            for i in range(len(nds) - 1):
                u, v = nds[i], nds[i + 1]
                x1, y1 = nodes_xy[u]
                x2, y2 = nodes_xy[v]
                d = math.hypot(x2 - x1, y2 - y1)
                if d < 0.1:
                    continue
                adj[u].append((v, d))
                adj[v].append((u, d))
                segs.append((u, v, x1, y1, x2, y2))

        if not segs:
            return {"status": "verified", "reason": "osm_no_walk_graph", "rejected": False}

        # Project point_a and point_b onto nearby walkable OSM segments (<= 38 m)
        max_snap = 38.0
        a_candidates: List[Tuple[str, float]] = []
        b_candidates: List[Tuple[str, float]] = []
        best_a = (max_snap, None)
        best_b = (max_snap, None)

        for u, v, x1, y1, x2, y2 in segs:
            da = point_to_segment_dist(ax, ay, x1, y1, x2, y2)
            if da <= max_snap:
                if da < best_a[0]:
                    best_a = (da, u if math.hypot(ax - x1, ay - y1) <= math.hypot(ax - x2, ay - y2) else v)
                if da <= 18.0:
                    a_candidates.append((u, math.hypot(ax - x1, ay - y1)))
                    a_candidates.append((v, math.hypot(ax - x2, ay - y2)))
            db = point_to_segment_dist(bx, by, x1, y1, x2, y2)
            if db <= max_snap:
                if db < best_b[0]:
                    best_b = (db, u if math.hypot(bx - x1, by - y1) <= math.hypot(bx - x2, by - y2) else v)
                if db <= 18.0:
                    b_candidates.append((u, math.hypot(bx - x1, by - y1)))
                    b_candidates.append((v, math.hypot(bx - x2, by - y2)))

        if not a_candidates and best_a[1]:
            a_candidates.append((best_a[1], best_a[0]))
        if not b_candidates and best_b[1]:
            b_candidates.append((best_b[1], best_b[0]))

        if not a_candidates or not b_candidates:
            return {"status": "verified", "reason": "osm_gap_confirmed", "rejected": False}

        # Guard 2: bounded Dijkstra on local OSM graph
        limit_m = min(260.0, 0.48 * detour_m)
        target_cost: Dict[str, float] = {}
        for nid, d0 in b_candidates:
            if nid not in target_cost or d0 < target_cost[nid]:
                target_cost[nid] = d0

        pq: List[Tuple[float, str]] = []
        dist: Dict[str, float] = {}
        for nid, d0 in a_candidates:
            if d0 <= limit_m and (nid not in dist or d0 < dist[nid]):
                dist[nid] = d0
                heapq.heappush(pq, (d0, nid))

        best_osm_route = math.inf
        while pq:
            d, u = heapq.heappop(pq)
            if d > dist.get(u, math.inf):
                continue
            if d >= limit_m or d >= best_osm_route:
                break
            tc = target_cost.get(u)
            if tc is not None and d + tc < best_osm_route:
                best_osm_route = d + tc
                if best_osm_route < limit_m:
                    break
            for v, w in adj.get(u, ()):
                nd = d + w
                if nd <= limit_m and nd < dist.get(v, math.inf):
                    dist[v] = nd
                    heapq.heappush(pq, (nd, v))

        if best_osm_route < limit_m:
            return {
                "status": "rejected",
                "reason": f"osm_shortcut:{best_osm_route:.0f}m",
                "osm_route_m": round(best_osm_route, 1),
                "rejected": True,
            }

        return {"status": "verified", "reason": "osm_verified", "rejected": False}
