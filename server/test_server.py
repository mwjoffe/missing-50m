"""Automated API, tile proxy, cache header, and latency test suite.

Run with:
    .venv/bin/python server/test_server.py
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

import requests

SERVER_DIR = Path(__file__).resolve().parent
ROOT_DIR = SERVER_DIR.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

import app as server_app  # noqa: E402
from graph_runtime import LAT0, LON0, M_PER_DEG_LAT, M_PER_DEG_LON, WALK_SPEED_MPS, ll_to_xy, xy_to_ll  # noqa: E402


def _assert(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def test_projection_roundtrip() -> None:
    _assert(abs(LAT0 - 43.7000) < 1e-9, "LAT0 mismatch")
    _assert(abs(LON0 - (-79.4000)) < 1e-9, "LON0 mismatch")
    _assert(abs(M_PER_DEG_LAT - 111132.0) < 1e-9, "M_PER_DEG_LAT mismatch")
    _assert(abs(WALK_SPEED_MPS - 1.25) < 1e-9, "WALK_SPEED_MPS mismatch")
    for lat, lon in ((43.6532, -79.3832), (43.7615, -79.4111), (43.6699, -79.4420)):
        x, y = ll_to_xy(lat, lon)
        lat2, lon2 = xy_to_ll(x, y)
        _assert(abs(lat - lat2) < 1e-9 and abs(lon - lon2) < 1e-9, "Projection roundtrip failed")
    print("[PASS] projection constants & roundtrip")


def test_tile_bounds_validation() -> None:
    # Downtown Toronto z=15 -> valid
    _assert(server_app.is_tile_in_gta(15, 11960, 9158), "Expected downtown Toronto tile in GTA")
    # Bad zoom
    _assert(not server_app.is_tile_in_gta(9, 186, 143), "Expected z=9 rejected")
    _assert(not server_app.is_tile_in_gta(21, 765440, 586112), "Expected z=21 rejected")
    # New York City z=15 -> outside GTA
    _assert(not server_app.is_tile_in_gta(15, 12314, 9649), "Expected NYC tile rejected")
    # Out-of-range x/y
    _assert(not server_app.is_tile_in_gta(10, 2000, 200), "Expected out-of-range y rejected")
    print("[PASS] tile GTA bounds validation")


def test_tile_ortho_fallback_and_cache() -> None:
    fake_tiny_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100  # < 1500 B
    fake_sat_jpg = b"\xff\xd8\xff\xe0" + b"SATDATA" * 300

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_cache = Path(tmpdir)
        orig_cache = server_app.TILE_CACHE_DIR
        server_app.TILE_CACHE_DIR = tmp_cache
        try:
            def fake_upstream(src: str, z: int, y: int, x: int):
                if src == "ortho":
                    # Simulate blank <1500B PNG returning None
                    if len(fake_tiny_png) < server_app.ORTHO_MIN_PNG_BYTES:
                        return None
                if src == "sat":
                    return (fake_sat_jpg, "jpg", "image/jpeg")
                return None

            with mock.patch.object(server_app, "_fetch_upstream_tile", side_effect=fake_upstream) as m:
                res = server_app.fetch_tile_singleflight("ortho", 15, 11960, 9158)
                _assert(res is not None, "Expected ortho fallback to succeed")
                data, mime = res
                _assert(data == fake_sat_jpg and mime == "image/jpeg", "Expected sat JPEG fallback bytes")
                # Atomic cache file created
                cached_ortho = tmp_cache / "ortho" / "15" / "11960" / "9158.jpg"
                cached_sat = tmp_cache / "sat" / "15" / "11960" / "9158.jpg"
                _assert(cached_ortho.is_file() and cached_sat.is_file(), "Expected cached ortho and sat files")

                # Second fetch must hit disk cache with zero upstream calls
                m.reset_mock()
                res2 = server_app.fetch_tile_singleflight("ortho", 15, 11960, 9158)
                _assert(res2 == (fake_sat_jpg, "image/jpeg"), "Expected cached fallback bytes")
                _assert(m.call_count == 0, "Expected disk cache hit with 0 upstream calls")
        finally:
            server_app.TILE_CACHE_DIR = orig_cache
    print("[PASS] ortho->sat fallback & atomic disk cache")


def test_live_http_endpoints() -> None:
    server = server_app.create_server(host="127.0.0.1", port=0, root_dir=ROOT_DIR)
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        # 1. GET /api/health
        r = requests.get(f"{base}/api/health", timeout=5)
        _assert(r.status_code == 200, f"/api/health returned {r.status_code}")
        _assert("no-cache" in r.headers.get("Cache-Control", ""), "Expected no-cache on /api/health")
        health = r.json()
        _assert(health.get("ok") is True, "health.ok should be True")
        for key in ("graph_loaded", "gaps", "nodes", "edges"):
            _assert(key in health, f"health missing key {key}")
        print(f"[PASS] GET /api/health -> {health}")

        # 2. GET /api/overview
        r = requests.get(f"{base}/api/overview", timeout=10)
        _assert(r.status_code == 200, f"/api/overview returned {r.status_code}")
        _assert("no-cache" in r.headers.get("Cache-Control", ""), "Expected no-cache on /api/overview")
        overview = r.json()
        _assert(isinstance(overview, dict), "/api/overview should return JSON object")
        n_gaps = len(overview.get("gaps", []))
        n_nbhd = len(overview.get("neighbourhoods", []))
        print(f"[PASS] GET /api/overview -> gaps={n_gaps}, neighbourhoods={n_nbhd}, bytes={len(r.content)}")

        # 3. GET /api/gap/<id>
        gap_id = "gap-001"
        if overview.get("gaps"):
            gap_id = overview["gaps"][0].get("id", "gap-001")
        r = requests.get(f"{base}/api/gap/{gap_id}", timeout=10)
        if health["gaps"] > 0:
            _assert(r.status_code == 200, f"/api/gap/{gap_id} returned {r.status_code}")
            detail = r.json()
            for key in ("gap", "detour_route", "shortcut_line", "before_isochrone", "after_isochrone", "before_reach", "after_reach", "unlocked_destinations", "local_layers"):
                _assert(key in detail, f"gap detail missing {key}")
            for rk in ("before_reach", "after_reach"):
                bundle = detail[rk]
                for m in ("5", "10", "15"):
                    _assert(m in bundle and isinstance(bundle[m], list), f"{rk} missing '{m}'")
                    if bundle[m]:
                        seg = bundle[m][0]
                        _assert(isinstance(seg, list) and len(seg) == 4, f"{rk}['{m}'] seg must be [x1,y1,x2,y2]")
            _assert(
                len(detail["after_reach"]["10"]) >= len(detail["before_reach"]["10"]),
                "Expected after_reach['10'] >= before_reach['10']",
            )
            print(
                f"[PASS] GET /api/gap/{gap_id} -> detour={detail['detour_route']['length_m']}m, "
                f"buildings={len(detail['local_layers']['buildings'])}, "
                f"unlocked={len(detail['unlocked_destinations'])}, "
                f"reach10={len(detail['before_reach']['10'])}->{len(detail['after_reach']['10'])}"
            )
            # Unknown gap -> 404
            r404 = requests.get(f"{base}/api/gap/gap-9999", timeout=5)
            _assert(r404.status_code == 404, f"Expected 404 for unknown gap, got {r404.status_code}")
        else:
            _assert(r.status_code == 404, "Expected 404 when no gaps loaded")
            print("[SKIP] GET /api/gap/<id> (no gaps loaded yet)")

        # 4. GET /api/area
        r = requests.get(f"{base}/api/area?lat=43.6532&lon=-79.3832&radius=1200", timeout=10)
        _assert(r.status_code == 200, f"/api/area returned {r.status_code}")
        area = r.json()
        _assert("local_layers" in area and "center" in area, "/api/area missing keys")
        print(f"[PASS] GET /api/area -> streets={len(area['local_layers']['streets'])}, buildings={len(area['local_layers']['buildings'])}")

        # Out-of-bounds area -> 400
        r_bad = requests.get(f"{base}/api/area?lat=40.7128&lon=-74.0060", timeout=5)
        _assert(r_bad.status_code == 400, f"Expected 400 for out-of-bounds area, got {r_bad.status_code}")

        # 5. GET /api/search
        r = requests.get(f"{base}/api/search?q=Emerson&limit=10", timeout=5)
        _assert(r.status_code == 200, f"/api/search returned {r.status_code}")
        sdata = r.json()
        _assert("results" in sdata and isinstance(sdata["results"], list), "/api/search missing results list")
        print(f"[PASS] GET /api/search?q=Emerson -> {len(sdata['results'])} results")

        # 6. POST /api/evaluate-links (warm latency check < 30 ms)
        eval_payload = {
            "center": {"lat": 43.6635, "lon": -79.4425},
            "links": [
                {
                    "a": {"lat": 43.6634, "lon": -79.4427},
                    "b": {"lat": 43.6636, "lon": -79.4423},
                }
            ],
        }
        # Warm-up call
        rw = requests.post(f"{base}/api/evaluate-links", json=eval_payload, timeout=10)
        _assert(rw.status_code == 200, f"/api/evaluate-links warm-up returned {rw.status_code}")
        times_ms = []
        server_times_ms = []
        for _ in range(5):
            t0 = time.perf_counter()
            re_resp = requests.post(f"{base}/api/evaluate-links", json=eval_payload, timeout=10)
            elapsed = (time.perf_counter() - t0) * 1000.0
            _assert(re_resp.status_code == 200, f"/api/evaluate-links returned {re_resp.status_code}")
            body = re_resp.json()
            _assert(body.get("ok") is True and len(body.get("links", [])) == 1, "Invalid evaluate-links response")
            for rk in ("before_reach", "after_reach"):
                _assert(rk in body and all(m in body[rk] and isinstance(body[rk][m], list) for m in ("5", "10", "15")), f"evaluate-links missing valid {rk}")
            times_ms.append(elapsed)
            server_times_ms.append(body.get("elapsed_ms", elapsed))
        med_srv = sorted(server_times_ms)[len(server_times_ms) // 2]
        print(
            f"[PASS] POST /api/evaluate-links -> median server={med_srv:.2f}ms (roundtrip={sorted(times_ms)[2]:.2f}ms), "
            f"reach10={len(body['before_reach']['10'])}->{len(body['after_reach']['10'])}"
        )
        _assert(med_srv < 30.0, f"Expected evaluate-links median server time < 30 ms, got {med_srv:.2f} ms")

        # Bad JSON -> 400
        r_bad_json = requests.post(
            f"{base}/api/evaluate-links",
            data=b"{bad-json",
            headers={"Content-Type": "application/json"},
            timeout=5,
        )
        _assert(r_bad_json.status_code == 400, f"Expected 400 for invalid JSON, got {r_bad_json.status_code}")

        # 7. GET /api/tile bounds enforcement & cache header (mocked upstream to stay fast/offline-safe)
        r_tile_bad_z = requests.get(f"{base}/api/tile/sat/8/93/71", timeout=5)
        _assert(r_tile_bad_z.status_code == 400, f"Expected 400 for z=8, got {r_tile_bad_z.status_code}")
        r_tile_oob = requests.get(f"{base}/api/tile/sat/15/12314/9649", timeout=5)
        _assert(r_tile_oob.status_code == 400, f"Expected 400 for NYC tile, got {r_tile_oob.status_code}")

        fake_jpg = b"\xff\xd8\xff\xe0" + b"TILE" * 100
        with mock.patch.object(server_app, "fetch_tile_singleflight", return_value=(fake_jpg, "image/jpeg")):
            r_tile_ok = requests.get(f"{base}/api/tile/sat/15/11960/9158", timeout=5)
            _assert(r_tile_ok.status_code == 200, f"Expected 200 for valid GTA tile, got {r_tile_ok.status_code}")
            _assert(r_tile_ok.headers.get("Cache-Control") == "public, max-age=86400", "Expected 86400 tile cache header")
            _assert(r_tile_ok.content == fake_jpg, "Unexpected tile bytes")
        print("[PASS] GET /api/tile validation & Cache-Control: public, max-age=86400")

        # 8. Static cache headers check if web/index.html exists
        if (ROOT_DIR / "web" / "index.html").is_file():
            r_idx = requests.get(f"{base}/", timeout=5)
            _assert(r_idx.status_code == 200, f"Expected 200 for /, got {r_idx.status_code}")
            _assert(
                r_idx.headers.get("Cache-Control") == "no-cache, no-store, must-revalidate",
                f"Expected no-cache on index.html, got {r_idx.headers.get('Cache-Control')}",
            )
            print("[PASS] Static index.html Cache-Control verified")
        else:
            print("[SKIP] Static web/index.html not created yet")
    finally:
        server.shutdown()
        server.server_close()


def main() -> None:
    test_projection_roundtrip()
    test_tile_bounds_validation()
    test_tile_ortho_fallback_and_cache()
    test_live_http_endpoints()
    print("\nALL SERVER TESTS PASSED")


if __name__ == "__main__":
    main()
