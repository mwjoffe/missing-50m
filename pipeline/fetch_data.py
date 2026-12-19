#!/usr/bin/env python3
"""Fetch and normalize all 15 City of Toronto Open Data CKAN datasets.

Pure Python 3 stdlib + requests only (no shapely, geopandas, scipy, pyproj, openpyxl).
Streams large CSV/ZIP files directly to disk and builds 500 m spatial tiles for
property parcels and building footprints.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from geo_utils import (
    LAT0,
    LON0,
    M_PER_DEG_LAT,
    M_PER_DEG_LON,
    TILE_SIZE_M,
    WALK_SPEED_MPS,
    bbox_of_pts,
    coord_to_xy,
    dp_simplify,
    dp_simplify_ring,
    in_sanity_bounds,
    iter_geojson_lines,
    iter_geojson_points,
    iter_geojson_polygons,
    ll_to_xy,
    polyline_length,
    ring_to_xy,
    tile_range_for_bbox,
)

ROOT = Path(__file__).resolve().parent.parent
RAW_DIR = ROOT / "data" / "raw"
PROC_DIR = ROOT / "data" / "processed"
LAYERS_DIR = PROC_DIR / "layers"
PARCEL_TILES_DIR = LAYERS_DIR / "parcel_tiles"
BUILDING_TILES_DIR = LAYERS_DIR / "building_tiles"

CKAN_BASE = "https://ckan0.cf.opendata.inter.prod-toronto.ca/api/3/action/package_show"
SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Missing50mToronto/1.0 (open-data-pipeline)"})

csv.field_size_limit(min(sys.maxsize, 50 * 1024 * 1024))


def log(msg: str) -> None:
    print(f"[fetch] {msg}", flush=True)


def get_package_resources(slug: str) -> List[dict]:
    r = SESSION.get(CKAN_BASE, params={"id": slug}, timeout=30)
    r.raise_for_status()
    data = r.json()
    if not data.get("success"):
        raise RuntimeError(f"CKAN package_show failed for {slug}: {data}")
    return data["result"]["resources"]


def pick_resource(resources: List[dict], prefer_patterns: Sequence[str], formats: Sequence[str] = ()) -> dict:
    fmt_set = {f.lower() for f in formats}
    for pat in prefer_patterns:
        rx = re.compile(pat, re.I)
        for res in resources:
            name = res.get("name") or ""
            url = res.get("url") or ""
            fmt = (res.get("format") or "").lower()
            if fmt_set and fmt not in fmt_set:
                continue
            if rx.search(name) or rx.search(url):
                return res
    if fmt_set:
        for res in resources:
            if (res.get("format") or "").lower() in fmt_set:
                return res
    raise RuntimeError(f"No matching resource for patterns={prefer_patterns}, formats={formats}")


def download_file(url: str, dest: Path, force: bool = False) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 100 and not force:
        log(f"cached {dest.name} ({dest.stat().st_size / 1e6:.1f} MB)")
        return dest
    tmp = dest.with_suffix(dest.suffix + ".part")
    log(f"downloading {dest.name} ...")
    t0 = time.time()
    with SESSION.get(url, stream=True, timeout=180) as r:
        r.raise_for_status()
        total = 0
        with open(tmp, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    f.write(chunk)
                    total += len(chunk)
    os.replace(tmp, dest)
    log(f"saved {dest.name} ({total / 1e6:.1f} MB in {time.time() - t0:.1f}s)")
    return dest


def load_geojson(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, obj: Any, compact: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        if compact:
            json.dump(obj, f, separators=(",", ":"))
        else:
            json.dump(obj, f, indent=2)
    os.replace(tmp, path)


def normalize_pedestrian(path: Path) -> int:
    gj = load_geojson(path)
    out = []
    for feat in gj.get("features", []):
        props = feat.get("properties") or {}
        rt = str(props.get("ROAD_TYPE") or props.get("road_type") or "").strip()
        desc = str(props.get("SIDEWALK_DESCRIPTION") or props.get("sidewalk_description") or "").strip()
        cw_raw = props.get("CROSSWALK") or props.get("crosswalk") or props.get("IS_CROSSWALK") or ""
        cw_str = str(cw_raw).strip().lower()
        is_cw = 1 if (
            cw_str in ("1", "true", "yes", "y", "crosswalk")
            or "crosswalk" in desc.lower()
            or "pxo" in desc.lower()
        ) else 0
        is_lane = 1 if (rt.lower() == "laneway" or "laneway" in desc.lower()) else 0
        for line in iter_geojson_lines(feat.get("geometry")):
            pts = []
            valid = True
            for c in line:
                if len(c) < 2:
                    continue
                lon, lat = c[0], c[1]
                if not in_sanity_bounds(lat, lon):
                    valid = False
                    break
                x, y = coord_to_xy(c)
                rx, ry = round(x, 1), round(y, 1)
                if not pts or pts[-1][0] != rx or pts[-1][1] != ry:
                    pts.append([rx, ry])
            if valid and len(pts) >= 2:
                d = round(polyline_length(pts), 2)
                if d >= 0.2:
                    out.append({
                        "pts": pts,
                        "d": d,
                        "rt": rt,
                        "desc": desc,
                        "cw": is_cw,
                        "lane": is_lane,
                    })
    save_json(LAYERS_DIR / "pedestrian_edges.json", out)
    log(f"pedestrian_edges.json: {len(out)} edges")
    return len(out)


def normalize_centreline(path: Path) -> int:
    gj = load_geojson(path)
    out = []
    for feat in gj.get("features", []):
        props = feat.get("properties") or {}
        name = str(
            props.get("LINEAR_NAME_FULL")
            or props.get("LF_NAME")
            or props.get("linear_name_full")
            or ""
        ).strip()
        cls = str(
            props.get("FEATURE_CODE_DESC")
            or props.get("FCODE_DESC")
            or props.get("feature_code_desc")
            or ""
        ).strip()
        cls_l = cls.lower()
        is_exp = 1 if ("expressway" in cls_l or "highway" in cls_l) else 0
        is_river = 1 if ("river" in cls_l or "creek" in cls_l or "tributary" in cls_l or "stream" in cls_l) else 0
        for line in iter_geojson_lines(feat.get("geometry")):
            pts = []
            valid = True
            for c in line:
                if len(c) < 2:
                    continue
                lon, lat = c[0], c[1]
                if not in_sanity_bounds(lat, lon):
                    valid = False
                    break
                x, y = coord_to_xy(c)
                rx, ry = round(x, 1), round(y, 1)
                if not pts or pts[-1][0] != rx or pts[-1][1] != ry:
                    pts.append([rx, ry])
            if valid and len(pts) >= 2:
                d = round(polyline_length(pts), 2)
                if d >= 0.5:
                    out.append({
                        "pts": pts,
                        "name": name,
                        "cls": cls,
                        "is_exp": is_exp,
                        "is_river": is_river,
                        "d": d,
                    })
    save_json(LAYERS_DIR / "centreline_edges.json", out)
    log(f"centreline_edges.json: {len(out)} edges")
    return len(out)


def normalize_waterbodies(path: Path) -> int:
    """IMPORTANT: Preserve FULL outer rings of Lake Ontario (do NOT drop out-of-bounds vertices)."""
    gj = load_geojson(path)
    out = []
    for feat in gj.get("features", []):
        props = feat.get("properties") or {}
        name = str(props.get("FEATURE_NAME") or props.get("NAME") or "").strip()
        wtype = str(props.get("FEATURE_CODE_DESC") or props.get("TYPE") or "").strip()
        geom = feat.get("geometry")
        if not geom:
            continue
        rings_xy = []
        for poly in iter_geojson_polygons(geom):
            if not poly:
                continue
            outer = ring_to_xy(poly[0], decimals=1)
            if len(outer) >= 4:
                if outer[0] != outer[-1]:
                    outer.append(outer[0])
                rings_xy.append(outer)
        if rings_xy:
            out.append({"rings": rings_xy, "name": name, "type": wtype})
    save_json(LAYERS_DIR / "waterbodies.json", out)
    log(f"waterbodies.json: {len(out)} features (full outer rings preserved)")
    return len(out)


def normalize_railways(path: Path) -> Tuple[int, int]:
    gj = load_geojson(path)
    out = []
    active_count = 0
    for feat in gj.get("features", []):
        props = feat.get("properties") or {}
        code = props.get("SUBTYPE_CODE") or props.get("FEATURE_CODE") or props.get("FCODE") or 0
        try:
            code_i = int(code)
        except Exception:
            code_i = 0
        desc = str(props.get("SUBTYPE_DESC") or props.get("FEATURE_CODE_DESC") or props.get("FCODE_DESC") or "").strip()
        is_active = (code_i == 2001) or (desc.lower() == "rail track")
        if is_active:
            active_count += 1
        for line in iter_geojson_lines(feat.get("geometry")):
            pts = [[round(coord_to_xy(c)[0], 1), round(coord_to_xy(c)[1], 1)] for c in line if len(c) >= 2]
            if len(pts) >= 2:
                out.append({"pts": pts, "code": code_i, "desc": desc, "active": 1 if is_active else 0})
    save_json(LAYERS_DIR / "railways.json", out)
    log(f"railways.json: {len(out)} lines ({active_count} active rail tracks)")
    return len(out), active_count


def normalize_green_spaces(path: Path) -> int:
    gj = load_geojson(path)
    out = []
    for feat in gj.get("features", []):
        props = feat.get("properties") or {}
        name = str(props.get("AREA_NAME") or props.get("NAME") or "").strip()
        gtype = str(props.get("AREA_CLASS") or props.get("AREA_DESC") or "").strip()
        rings_xy = []
        for poly in iter_geojson_polygons(feat.get("geometry")):
            if not poly:
                continue
            outer = ring_to_xy(poly[0], decimals=1)
            if len(outer) >= 4:
                if outer[0] != outer[-1]:
                    outer.append(outer[0])
                rings_xy.append(outer)
        if rings_xy:
            out.append({"rings": rings_xy, "name": name, "type": gtype})
    save_json(LAYERS_DIR / "green_spaces.json", out)
    log(f"green_spaces.json: {len(out)} polygons")
    return len(out)


def _col_letters_to_idx(ref: str) -> int:
    col = 0
    for ch in ref:
        if ch.isalpha():
            col = col * 26 + (ord(ch.upper()) - ord("A") + 1)
        else:
            break
    return col - 1


def parse_2021_census_xlsx(path: Path) -> Dict[str, dict]:
    """Parse Toronto 2021 Neighbourhood Profiles (158-model XLSX) with stdlib only."""
    ns = {"s": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    stats_by_name: Dict[str, dict] = {}
    with zipfile.ZipFile(path, "r") as z:
        shared: List[str] = []
        if "xl/sharedStrings.xml" in z.namelist():
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            for si in root.findall("s:si", ns):
                parts = [t.text or "" for t in si.findall(".//s:t", ns)]
                shared.append("".join(parts))

        # Find first worksheet
        sheet_names = sorted(n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
        if not sheet_names:
            return stats_by_name
        ws_root = ET.fromstring(z.read(sheet_names[0]))

        def cell_val(c) -> str:
            t = c.attrib.get("t", "")
            v_el = c.find("s:v", ns)
            if t == "inlineStr":
                parts = [x.text or "" for x in c.findall(".//s:t", ns)]
                return "".join(parts)
            if v_el is None or v_el.text is None:
                return ""
            if t == "s":
                idx = int(v_el.text)
                return shared[idx] if 0 <= idx < len(shared) else ""
            return v_el.text

        headers: Dict[int, str] = {}
        rows_data: List[Dict[int, str]] = []
        for row in ws_root.findall(".//s:sheetData/s:row", ns):
            r_dict: Dict[int, str] = {}
            for c in row.findall("s:c", ns):
                ref = c.attrib.get("r", "A1")
                ci = _col_letters_to_idx(ref)
                val = cell_val(c).strip()
                if val:
                    r_dict[ci] = val
            if not headers and r_dict:
                # Header row has neighbourhood names (many columns)
                if len(r_dict) > 100 and any("neighbourhood" in v.lower() for v in r_dict.values()):
                    headers = r_dict
                    continue
            if headers and r_dict:
                rows_data.append(r_dict)

        if not headers:
            log("WARN: could not find header row in 2021 census XLSX")
            return stats_by_name

        # Column 0 is usually "Neighbourhood Name" (characteristic label)
        label_col = 0
        nbhd_cols: Dict[int, str] = {}
        for ci, val in headers.items():
            if ci == 0:
                continue
            nbhd_cols[ci] = val
            stats_by_name[val] = {
                "pop_2021": 0,
                "seniors": 0,
                "children": 0,
                "median_income": 0,
                "walk_commuters": 0,
                "transit_commuters": 0,
                "total_commuters": 0,
            }

        def to_num(s: str) -> float:
            try:
                return float(str(s).replace(",", "").replace("$", "").strip())
            except Exception:
                return 0.0

        for r_dict in rows_data:
            label = r_dict.get(label_col, "").strip()
            ll = label.lower()
            if ll == "total - age groups of the population - 25% sample data" or ll.startswith("population, 2021"):
                key = "pop_2021"
            elif "population, 2021" in ll:
                key = "pop_2021"
            elif ll == "65 years and over":
                key = "seniors"
            elif ll == "0 to 14 years":
                key = "children"
            elif "median total income in 2020 among recipients" in ll:
                key = "median_income"
            elif ll == "total - main mode of commuting for the employed labour force aged 15 years and over in private households with a usual place of work or no fixed workplace address - 25% sample data":
                key = "total_commuters"
            elif ll == "public transit":
                key = "transit_commuters"
            elif ll == "walked":
                key = "walk_commuters"
            else:
                key = None

            if not key:
                continue
            for ci, nname in nbhd_cols.items():
                if ci not in r_dict:
                    continue
                v = to_num(r_dict[ci])
                st = stats_by_name[nname]
                if key == "pop_2021" and st["pop_2021"] == 0 and v > 0:
                    st["pop_2021"] = int(round(v))
                elif key == "seniors" and st["seniors"] == 0 and v > 0:
                    st["seniors"] = int(round(v))
                elif key == "children" and st["children"] == 0 and v > 0:
                    st["children"] = int(round(v))
                elif key == "median_income" and st["median_income"] == 0 and v > 0:
                    st["median_income"] = int(round(v))
                elif key in ("total_commuters", "transit_commuters", "walk_commuters") and st[key] == 0 and v > 0:
                    st[key] = int(round(v))

    return stats_by_name


def _norm_nbhd_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", name.lower())


def normalize_neighbourhoods(nbhd_path: Path, census_xlsx_path: Path) -> Tuple[int, int]:
    gj = load_geojson(nbhd_path)
    census_raw = parse_2021_census_xlsx(census_xlsx_path)
    census_by_key = {_norm_nbhd_key(k): v for k, v in census_raw.items()}

    out = []
    matched = 0
    total_pop = 0
    for idx, feat in enumerate(gj.get("features", [])):
        props = feat.get("properties") or {}
        name = str(props.get("AREA_NAME") or props.get("NAME") or "").strip()
        code = str(props.get("AREA_SHORT_CODE") or props.get("AREA_ID") or idx).strip()
        clean_name = re.sub(r"\s*\(\d+\)\s*$", "", name).strip()
        st = census_by_key.get(_norm_nbhd_key(clean_name)) or census_by_key.get(_norm_nbhd_key(name))
        if st and st["pop_2021"] > 0:
            matched += 1
        pop = st["pop_2021"] if st else 0
        total_pop += pop
        tot_c = st["total_commuters"] if st else 0
        seniors_pct = round(100.0 * st["seniors"] / pop, 1) if (st and pop > 0) else 0.0
        children_pct = round(100.0 * st["children"] / pop, 1) if (st and pop > 0) else 0.0
        walk_share = round(100.0 * st["walk_commuters"] / tot_c, 1) if (st and tot_c > 0) else 0.0
        transit_share = round(100.0 * st["transit_commuters"] / tot_c, 1) if (st and tot_c > 0) else 0.0
        median_inc = st["median_income"] if st else 0

        rings_xy = []
        all_pts = []
        for poly in iter_geojson_polygons(feat.get("geometry")):
            if not poly:
                continue
            outer = ring_to_xy(poly[0], decimals=1)
            if len(outer) >= 4:
                if outer[0] != outer[-1]:
                    outer.append(outer[0])
                rings_xy.append(outer)
                all_pts.extend(outer)
        if not rings_xy:
            continue
        cx = round(sum(p[0] for p in all_pts) / len(all_pts), 1)
        cy = round(sum(p[1] for p in all_pts) / len(all_pts), 1)
        out.append({
            "id": idx,
            "code": code,
            "name": clean_name,
            "pop_2021": pop,
            "seniors_pct": seniors_pct,
            "children_pct": children_pct,
            "walk_share": walk_share,
            "transit_share": transit_share,
            "median_income": median_inc,
            "cx": cx,
            "cy": cy,
            "rings": rings_xy,
        })
    save_json(LAYERS_DIR / "neighbourhoods.json", out)
    log(f"neighbourhoods.json: {len(out)} polygons ({matched}/{len(out)} census matched, pop={total_pop:,})")
    return len(out), total_pop


def normalize_ttc_gtfs(zip_path: Path) -> Tuple[int, int]:
    """Stream TTC GTFS directly from ZIP to produce ttc_stops.json and ttc_rapid_lines.json."""
    with zipfile.ZipFile(zip_path, "r") as z:
        names = set(z.namelist())
        # 1. Routes
        routes: Dict[str, dict] = {}
        with z.open("routes.txt") as f:
            for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                rid = row.get("route_id", "").strip()
                rshort = row.get("route_short_name", "").strip()
                rlong = row.get("route_long_name", "").strip()
                rtype = int(row.get("route_type", "3") or 3)
                color = row.get("route_color", "").strip()
                routes[rid] = {"short": rshort, "long": rlong, "type": rtype, "color": color}

        # 2. Weekday service IDs
        weekday_services = set()
        if "calendar.txt" in names:
            with z.open("calendar.txt") as f:
                for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                    if row.get("monday") == "1" or row.get("tuesday") == "1" or row.get("wednesday") == "1":
                        weekday_services.add(row.get("service_id", "").strip())

        # 3. Trips
        trip_to_route: Dict[str, str] = {}
        rapid_shapes: Dict[str, Tuple[str, str]] = {}  # shape_id -> (route_id, route_short)
        with z.open("trips.txt") as f:
            for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                sid = row.get("service_id", "").strip()
                tid = row.get("trip_id", "").strip()
                rid = row.get("route_id", "").strip()
                if weekday_services and sid not in weekday_services:
                    continue
                trip_to_route[tid] = rid
                rinfo = routes.get(rid)
                shid = row.get("shape_id", "").strip()
                if rinfo and shid:
                    is_rapid = rinfo["type"] in (1, 2) or rinfo["short"] in ("1", "2", "3", "4", "5", "6")
                    if is_rapid and shid not in rapid_shapes:
                        rapid_shapes[shid] = (rid, rinfo["short"])

        # 4. Stop times (streamed)
        stop_weekday_trips: Dict[str, int] = defaultdict(int)
        stop_peak_trips: Dict[str, int] = defaultdict(int)
        stop_routes: Dict[str, set] = defaultdict(set)
        with z.open("stop_times.txt") as f:
            reader = csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig"))
            for row in reader:
                tid = row.get("trip_id", "").strip()
                rid = trip_to_route.get(tid)
                if not rid:
                    continue
                st_id = row.get("stop_id", "").strip()
                stop_weekday_trips[st_id] += 1
                rinfo = routes.get(rid)
                if rinfo and rinfo["short"]:
                    stop_routes[st_id].add(rinfo["short"])
                dep = row.get("departure_time", "")
                if dep and len(dep) >= 2:
                    try:
                        hh = int(dep.split(":")[0])
                        if (7 <= hh < 9) or (16 <= hh < 18):
                            stop_peak_trips[st_id] += 1
                    except Exception:
                        pass

        # 5. Stops
        stops_out = []
        with z.open("stops.txt") as f:
            for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                st_id = row.get("stop_id", "").strip()
                try:
                    lat = float(row["stop_lat"])
                    lon = float(row["stop_lon"])
                except Exception:
                    continue
                if not in_sanity_bounds(lat, lon):
                    continue
                x, y = ll_to_xy(lat, lon)
                wday = stop_weekday_trips.get(st_id, 0)
                peak = stop_peak_trips.get(st_id, 0)
                peak_tph = round(peak / 4.0, 1)
                rset = sorted(stop_routes.get(st_id, set()))
                has_rapid = any(
                    (r in ("1", "2", "3", "4", "5", "6")) for r in rset
                )
                high_freq = bool(has_rapid or peak_tph >= 6.0 or wday >= 120)
                stops_out.append({
                    "id": st_id,
                    "name": row.get("stop_name", "").strip(),
                    "lat": round(lat, 6),
                    "lon": round(lon, 6),
                    "x": round(x, 1),
                    "y": round(y, 1),
                    "routes": rset[:8],
                    "weekday_trips": wday,
                    "peak_tph": peak_tph,
                    "high_freq": high_freq,
                })

        # 6. Rapid transit shapes (pick longest representative shapes per rapid route)
        shape_pts: Dict[str, List[Tuple[int, float, float]]] = defaultdict(list)
        if "shapes.txt" in names and rapid_shapes:
            with z.open("shapes.txt") as f:
                for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig")):
                    shid = row.get("shape_id", "").strip()
                    if shid not in rapid_shapes:
                        continue
                    try:
                        seq = int(row["shape_pt_sequence"])
                        lat = float(row["shape_pt_lat"])
                        lon = float(row["shape_pt_lon"])
                    except Exception:
                        continue
                    x, y = ll_to_xy(lat, lon)
                    shape_pts[shid].append((seq, x, y))

        rapid_by_short: Dict[str, List[Tuple[float, str, dict]]] = defaultdict(list)
        for shid, pts_list in shape_pts.items():
            if len(pts_list) < 2:
                continue
            pts_list.sort(key=lambda t: t[0])
            pts = [[round(p[1], 1), round(p[2], 1)] for p in pts_list]
            simp = dp_simplify(pts, 12.0)
            length = polyline_length(simp)
            rid, rshort = rapid_shapes[shid]
            rinfo = routes.get(rid, {})
            color = ("#" + rinfo["color"]) if rinfo.get("color") else "#D97706"
            rapid_by_short[rshort].append((length, shid, {
                "id": f"line-{rshort}-{shid}",
                "name": f"Line {rshort} {rinfo.get('long', '')}".strip(),
                "short": rshort,
                "color": color,
                "pts": simp,
            }))

        rapid_out = []
        for rshort, items in sorted(rapid_by_short.items()):
            items.sort(key=lambda t: -t[0])
            for _, _, item in items[:3]:
                rapid_out.append(item)

    save_json(LAYERS_DIR / "ttc_stops.json", stops_out)
    save_json(LAYERS_DIR / "ttc_rapid_lines.json", rapid_out)
    log(f"ttc_stops.json: {len(stops_out)} stops; ttc_rapid_lines.json: {len(rapid_out)} lines")
    return len(stops_out), len(rapid_out)


def normalize_points_geojson(path: Path, out_name: str, name_keys: Sequence[str], type_keys: Sequence[str] = ()) -> int:
    gj = load_geojson(path)
    out = []
    for idx, feat in enumerate(gj.get("features", [])):
        props = feat.get("properties") or {}
        name = ""
        for k in name_keys:
            v = props.get(k)
            if v:
                name = str(v).strip()
                break
        ftype = ""
        for k in type_keys:
            v = props.get(k)
            if v:
                ftype = str(v).strip()
                break
        for c in iter_geojson_points(feat.get("geometry")):
            if len(c) < 2:
                continue
            lon, lat = c[0], c[1]
            if not in_sanity_bounds(lat, lon):
                continue
            x, y = ll_to_xy(lat, lon)
            out.append({
                "id": f"{out_name.split('.')[0]}-{idx}",
                "name": name or f"Unnamed {out_name}",
                "type": ftype,
                "lat": round(lat, 6),
                "lon": round(lon, 6),
                "x": round(x, 1),
                "y": round(y, 1),
            })
            break
    save_json(LAYERS_DIR / out_name, out)
    log(f"{out_name}: {len(out)} points")
    return len(out)


def normalize_libraries(path: Path) -> int:
    if path.suffix.lower() == ".geojson":
        return normalize_points_geojson(
            path,
            "libraries.json",
            ["BranchName", "BRANCH_NAME", "NAME", "name"],
            ["District", "DISTRICT"],
        )
    out = []
    with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
        for idx, row in enumerate(csv.DictReader(f)):
            try:
                lat = float(row.get("Lat") or row.get("LAT") or row.get("Latitude") or 0)
                lon = float(row.get("Long") or row.get("LON") or row.get("Longitude") or 0)
            except Exception:
                continue
            if not in_sanity_bounds(lat, lon):
                continue
            x, y = ll_to_xy(lat, lon)
            out.append({
                "id": f"lib-{row.get('BranchCode') or idx}",
                "name": (row.get("BranchName") or row.get("NAME") or f"Library {idx}").strip(),
                "type": "Library",
                "lat": round(lat, 6),
                "lon": round(lon, 6),
                "x": round(x, 1),
                "y": round(y, 1),
            })
    save_json(LAYERS_DIR / "libraries.json", out)
    log(f"libraries.json: {len(out)} points")
    return len(out)


def _norm_addr(s: str) -> str:
    s = (s or "").upper().strip()
    s = re.sub(r"\s+", " ", s)
    return s


def normalize_apartments(apt_csv: Path, addr_csv: Path) -> int:
    """Geocode RentSafeTO apartments by streaming address-points CSV."""
    apts = []
    needed_addrs: Dict[str, List[int]] = defaultdict(list)
    with open(apt_csv, "r", encoding="utf-8-sig", errors="replace") as f:
        for idx, row in enumerate(csv.DictReader(f)):
            raw_addr = (row.get("SITE_ADDRESS") or "").strip()
            units_raw = row.get("CONFIRMED_UNITS") or row.get("TOTAL_UNITS") or "0"
            storeys_raw = row.get("CONFIRMED_STOREYS") or row.get("STOREYS") or "0"
            try:
                units = int(float(units_raw))
            except Exception:
                units = 0
            try:
                storeys = int(float(storeys_raw))
            except Exception:
                storeys = 0
            if units <= 0:
                continue
            key = _norm_addr(raw_addr)
            apts.append({
                "id": f"apt-{row.get('_id') or idx}",
                "address": raw_addr,
                "key": key,
                "units": units,
                "storeys": storeys,
                "lat": None,
                "lon": None,
            })
            if key:
                needed_addrs[key].append(len(apts) - 1)

    log(f"loaded {len(apts)} RentSafeTO buildings ({sum(a['units'] for a in apts):,} units), streaming address points ...")

    exact_matches = 0
    with open(addr_csv, "r", encoding="utf-8-sig", errors="replace") as f:
        reader = csv.DictReader(f)
        for row in reader:
            addr_full = _norm_addr(row.get("ADDRESS_FULL") or "")
            if not addr_full:
                num = (row.get("ADDRESS_NUMBER") or "").strip()
                lname = (row.get("LINEAR_NAME_FULL") or "").strip()
                addr_full = _norm_addr(f"{num} {lname}")
            idxs = needed_addrs.get(addr_full)
            if not idxs:
                continue
            lon_s = row.get("LONGITUDE") or ""
            lat_s = row.get("LATITUDE") or ""
            if not lon_s or not lat_s:
                geom_s = row.get("geometry") or ""
                if geom_s:
                    try:
                        g = json.loads(geom_s)
                        for c in iter_geojson_points(g):
                            lon_s, lat_s = str(c[0]), str(c[1])
                            break
                    except Exception:
                        continue
            try:
                lat = float(lat_s)
                lon = float(lon_s)
            except Exception:
                continue
            if not in_sanity_bounds(lat, lon):
                continue
            for ai in idxs:
                if apts[ai]["lat"] is None:
                    apts[ai]["lat"] = round(lat, 6)
                    apts[ai]["lon"] = round(lon, 6)
                    exact_matches += 1

    out = []
    for a in apts:
        if a["lat"] is not None:
            x, y = ll_to_xy(a["lat"], a["lon"])
            out.append({
                "id": a["id"],
                "address": a["address"],
                "units": a["units"],
                "storeys": a["storeys"],
                "lat": a["lat"],
                "lon": a["lon"],
                "x": round(x, 1),
                "y": round(y, 1),
            })
    save_json(LAYERS_DIR / "apartment_buildings.json", out)
    log(f"apartment_buildings.json: {len(out)} geocoded ({sum(a['units'] for a in out):,} units, exact={exact_matches})")
    return len(out)


def _flush_tiles(tiles: Dict[Tuple[int, int], list], target_dir: Path) -> int:
    target_dir.mkdir(parents=True, exist_ok=True)
    for old in target_dir.glob("*.json"):
        old.unlink()
    count = 0
    for (tx, ty), items in tiles.items():
        if items:
            save_json(target_dir / f"{tx}_{ty}.json", items)
            count += 1
    return count


def tile_polygons_from_csv(
    csv_path: Path,
    target_dir: Path,
    height_key: Optional[str] = None,
    simplify_tol: float = 0.0,
) -> Tuple[int, int]:
    """Stream GeoJSON-in-CSV polygon dataset into 500 m JSON spatial tiles."""
    tiles: Dict[Tuple[int, int], list] = defaultdict(list)
    total = 0
    t0 = time.time()
    with open(csv_path, "r", encoding="utf-8-sig", errors="replace") as f:
        reader = csv.DictReader(f)
        for row in reader:
            geom_s = row.get("geometry") or ""
            if not geom_s or "{" not in geom_s:
                continue
            try:
                geom = json.loads(geom_s)
            except Exception:
                continue
            h_val = 0.0
            if height_key:
                try:
                    h_val = round(float(row.get(height_key) or 0.0), 1)
                except Exception:
                    h_val = 0.0
            for poly in iter_geojson_polygons(geom):
                if not poly or len(poly[0]) < 4:
                    continue
                ring = ring_to_xy(poly[0], decimals=1)
                if len(ring) < 4:
                    continue
                if ring[0] != ring[-1]:
                    ring.append(ring[0])
                if simplify_tol > 0.0 and len(ring) > 8:
                    ring = dp_simplify_ring(ring, simplify_tol)
                bb = bbox_of_pts(ring)
                # Rough bbox area for fast residential parcel checks
                area_m2 = round((bb[2] - bb[0]) * (bb[3] - bb[1]), 1)
                rec = {"r": ring, "b": [round(bb[0], 1), round(bb[1], 1), round(bb[2], 1), round(bb[3], 1)]}
                if height_key:
                    rec["h"] = h_val
                else:
                    rec["a"] = area_m2
                tx0, ty0, tx1, ty1 = tile_range_for_bbox(bb, TILE_SIZE_M)
                # Guard against absurdly huge multi-km polygons spamming tiles
                if (tx1 - tx0 + 1) * (ty1 - ty0 + 1) > 40:
                    continue
                for tx in range(tx0, tx1 + 1):
                    for ty in range(ty0, ty1 + 1):
                        tiles[(tx, ty)].append(rec)
                total += 1
                if total % 100000 == 0:
                    log(f"  tiled {total:,} polygons into {len(tiles):,} tiles ({time.time() - t0:.1f}s)")
    n_tiles = _flush_tiles(tiles, target_dir)
    log(f"{target_dir.name}: {total:,} polygons across {n_tiles:,} tiles in {time.time() - t0:.1f}s")
    return total, n_tiles


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="Re-download cached raw files")
    ap.add_argument("--skip-tiles", action="store_true", help="Skip parcel/building tiling if already built")
    args = ap.parse_args()

    RAW_DIR.mkdir(parents=True, exist_ok=True)
    LAYERS_DIR.mkdir(parents=True, exist_ok=True)

    counts: Dict[str, Any] = {}
    fetched_at = datetime.now(timezone.utc).isoformat()

    # 1. Pedestrian Network
    res = get_package_resources("pedestrian-network")
    r_ped = pick_resource(res, [r"4326\.geojson$"], ["geojson"])
    p_ped = download_file(r_ped["url"], RAW_DIR / "pedestrian_network_4326.geojson", args.force)
    counts["pedestrian_edges"] = normalize_pedestrian(p_ped)

    # 2. Toronto Centreline (TCL)
    res = get_package_resources("toronto-centreline-tcl")
    r_tcl = pick_resource(res, [r"4326\.geojson$"], ["geojson"])
    p_tcl = download_file(r_tcl["url"], RAW_DIR / "centreline_4326.geojson", args.force)
    counts["centreline_edges"] = normalize_centreline(p_tcl)

    # 3. Waterbodies & Rivers
    res = get_package_resources("topographic-mapping-waterbodies-and-rivers")
    r_wat = pick_resource(res, [r"4326\.geojson$"], ["geojson"])
    p_wat = download_file(r_wat["url"], RAW_DIR / "waterbodies_4326.geojson", args.force)
    counts["waterbodies"] = normalize_waterbodies(p_wat)

    # 4. Railways
    res = get_package_resources("topographic-mapping-railway")
    r_rail = pick_resource(res, [r"4326\.geojson$"], ["geojson"])
    p_rail = download_file(r_rail["url"], RAW_DIR / "railways_4326.geojson", args.force)
    rc_all, rc_act = normalize_railways(p_rail)
    counts["railway_lines"] = rc_all
    counts["railway_active_tracks"] = rc_act

    # 5. Green Spaces
    res = get_package_resources("green-spaces")
    r_gs = pick_resource(res, [r"4326\.geojson$"], ["geojson"])
    p_gs = download_file(r_gs["url"], RAW_DIR / "green_spaces_4326.geojson", args.force)
    counts["green_spaces"] = normalize_green_spaces(p_gs)

    # 6 & 7. Neighbourhoods + 2021 Census Profiles XLSX
    res_nb = get_package_resources("neighbourhoods")
    r_nb = pick_resource(res_nb, [r"Neighbourhoods - 4326\.geojson$"], ["geojson"])
    p_nb = download_file(r_nb["url"], RAW_DIR / "neighbourhoods_4326.geojson", args.force)

    res_np = get_package_resources("neighbourhood-profiles")
    r_np = pick_resource(res_np, [r"2021-158-model"], ["xlsx"])
    p_np = download_file(r_np["url"], RAW_DIR / "nbhd_2021_census_profile_158.xlsx", args.force)
    nb_cnt, pop_total = normalize_neighbourhoods(p_nb, p_np)
    counts["neighbourhoods"] = nb_cnt
    counts["total_pop_2021"] = pop_total

    # 8. TTC GTFS
    res_ttc = get_package_resources("ttc-routes-and-schedules")
    r_ttc = pick_resource(res_ttc, [r"ttc|routes|schedules"], ["zip"])
    p_ttc = download_file(r_ttc["url"], RAW_DIR / "ttc_gtfs.zip", args.force)
    st_cnt, rl_cnt = normalize_ttc_gtfs(p_ttc)
    counts["ttc_stops"] = st_cnt
    counts["ttc_rapid_lines"] = rl_cnt

    # 9. Schools
    res_sch = get_package_resources("school-locations-all-types")
    r_sch = pick_resource(res_sch, [r"4326\.geojson$"], ["geojson"])
    p_sch = download_file(r_sch["url"], RAW_DIR / "schools_4326.geojson", args.force)
    counts["schools"] = normalize_points_geojson(
        p_sch, "schools.json",
        ["NAME", "SCHOOL_NAME", "name"],
        ["SCHOOL_TYPE_DESC", "SCHOOL_TYPE", "BOARD_NAME"],
    )

    # 10. Libraries
    res_lib = get_package_resources("library-branch-general-information")
    r_lib = pick_resource(res_lib, [r"4326\.geojson$"], ["geojson"])
    p_lib = download_file(r_lib["url"], RAW_DIR / "libraries_4326.geojson", args.force)
    counts["libraries"] = normalize_libraries(p_lib)

    # 11. Parks & Recreation Facilities
    res_pk = get_package_resources("parks-and-recreation-facilities")
    r_pk = pick_resource(res_pk, [r"4326\.geojson$"], ["geojson"])
    p_pk = download_file(r_pk["url"], RAW_DIR / "parks_rec_4326.geojson", args.force)
    counts["parks_rec"] = normalize_points_geojson(
        p_pk, "parks_rec.json",
        ["ASSET_NAME", "NAME", "LOCATION_NAME", "name"],
        ["TYPE", "FACILITY_TYPE", "ASSET_CLASS"],
    )

    # 12 & 13. Apartment Building Registration + Address Points
    res_apt = get_package_resources("apartment-building-registration")
    r_apt = pick_resource(res_apt, [r"\.csv$"], ["csv"])
    p_apt = download_file(r_apt["url"], RAW_DIR / "apartments.csv", args.force)

    res_addr = get_package_resources("address-points-municipal-toronto-one-address-repository")
    r_addr = pick_resource(res_addr, [r"4326\.csv$"], ["csv"])
    p_addr = download_file(r_addr["url"], RAW_DIR / "address_points_4326.csv", args.force)
    counts["apartment_buildings"] = normalize_apartments(p_apt, p_addr)

    # 14 & 15. Property Boundaries + Building Outlines (500 m spatial tiles)
    if not args.skip_tiles or not any(PARCEL_TILES_DIR.glob("*.json")):
        res_par = get_package_resources("property-boundaries")
        r_par = pick_resource(res_par, [r"4326\.csv$"], ["csv"])
        p_par = download_file(r_par["url"], RAW_DIR / "property_boundaries_4326.csv", args.force)
        p_cnt, pt_cnt = tile_polygons_from_csv(p_par, PARCEL_TILES_DIR, height_key=None, simplify_tol=0.0)
        counts["parcels"] = p_cnt
        counts["parcel_tiles"] = pt_cnt
    else:
        counts["parcel_tiles"] = len(list(PARCEL_TILES_DIR.glob("*.json")))

    if not args.skip_tiles or not any(BUILDING_TILES_DIR.glob("*.json")):
        res_bld = get_package_resources("topographic-mapping-building-outlines")
        r_bld = pick_resource(res_bld, [r"4326\.csv$"], ["csv"])
        p_bld = download_file(r_bld["url"], RAW_DIR / "building_outlines_4326.csv", args.force)
        b_cnt, bt_cnt = tile_polygons_from_csv(p_bld, BUILDING_TILES_DIR, height_key="DERIVED_HEIGHT", simplify_tol=0.4)
        counts["buildings"] = b_cnt
        counts["building_tiles"] = bt_cnt
    else:
        counts["building_tiles"] = len(list(BUILDING_TILES_DIR.glob("*.json")))

    manifest = {
        "project": "The Missing 50 Metres (Toronto)",
        "fetched_at": fetched_at,
        "projection": {
            "type": "equirectangular_tangent_plane",
            "LAT0": LAT0,
            "LON0": LON0,
            "M_PER_DEG_LAT": M_PER_DEG_LAT,
            "M_PER_DEG_LON": M_PER_DEG_LON,
            "WALK_SPEED_MPS": WALK_SPEED_MPS,
            "TILE_SIZE_M": TILE_SIZE_M,
        },
        "counts": counts,
        "layers": sorted(p.name for p in LAYERS_DIR.glob("*.json")),
    }
    save_json(ROOT / "DATA_MANIFEST.json", manifest, compact=False)
    log("DONE! DATA_MANIFEST.json written.")


if __name__ == "__main__":
    main()
