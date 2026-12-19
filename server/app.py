"""Dual-stack ThreadingHTTPServer for The Missing 50 Metres (Toronto).

Serves static assets from web/, 7 live REST API routes, and a bounded,
single-flight, disk-cached GTA aerial tile proxy (sat + 2025 8 cm ortho).
Pure Python 3 stdlib + numpy + requests (no Flask/FastAPI/shapely).
"""
from __future__ import annotations

import argparse
import gzip
import json
import math
import mimetypes
import os
import re
import socket
import sys
import threading
import time
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import requests

# Ensure sibling imports work whether invoked as `python server/app.py` or module
SERVER_DIR = Path(__file__).resolve().parent
ROOT_DIR = SERVER_DIR.parent
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from graph_runtime import GraphRuntime  # noqa: E402

WEB_DIR = ROOT_DIR / "web"
TILE_CACHE_DIR = ROOT_DIR / "data" / "tile_cache"

# Bounded GTA tile proxy configuration (anti-open-proxy)
GTA_MIN_LAT = 43.45
GTA_MAX_LAT = 43.95
GTA_MIN_LON = -79.75
GTA_MAX_LON = -79.00
TILE_MIN_Z = 10
TILE_MAX_Z = 20
ORTHO_MIN_PNG_BYTES = 1500

TILE_UPSTREAMS = {
    "sat": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
    "ortho": "https://gis.toronto.ca/arcgis/rest/services/basemap/cot_ortho_2025_color_8cm/MapServer/tile/{z}/{y}/{x}",
}
TILE_PATH_RE = re.compile(r"^/api/tile/(sat|ortho)/(\d+)/(\d+)/(\d+)$")
GAP_PATH_RE = re.compile(r"^/api/gap/([A-Za-z0-9_-]+)$")

NO_CACHE_EXTS = {".html", ".js", ".mjs", ".css", ".json"}

# Extra MIME types for clean static serving
mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("application/javascript", ".mjs")
mimetypes.add_type("image/svg+xml", ".svg")
mimetypes.add_type("image/webp", ".webp")

# Single-flight concurrency state for tile fetches
_TILE_LOCK = threading.Lock()
_TILE_INFLIGHT: Dict[str, threading.Event] = {}
_HTTP_LOCAL = threading.local()


def _get_requests_session() -> requests.Session:
    sess = getattr(_HTTP_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.headers.update({"User-Agent": "Missing50mToronto/1.0 (+local-tile-cache)"})
        _HTTP_LOCAL.session = sess
    return sess


def tile_bounds_latlon(z: int, y: int, x: int) -> Tuple[float, float, float, float]:
    """Return (min_lat, min_lon, max_lat, max_lon) for a Web Mercator tile."""
    n = 1 << z
    lon_min = x / n * 360.0 - 180.0
    lon_max = (x + 1) / n * 360.0 - 180.0
    lat_max = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * y / n))))
    lat_min = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * (y + 1) / n))))
    return lat_min, lon_min, lat_max, lon_max


def is_tile_in_gta(z: int, y: int, x: int) -> bool:
    if not (TILE_MIN_Z <= z <= TILE_MAX_Z):
        return False
    n = 1 << z
    if not (0 <= x < n and 0 <= y < n):
        return False
    lat_min, lon_min, lat_max, lon_max = tile_bounds_latlon(z, y, x)
    if lat_max < GTA_MIN_LAT or lat_min > GTA_MAX_LAT:
        return False
    if lon_max < GTA_MIN_LON or lon_min > GTA_MAX_LON:
        return False
    return True


def _detect_image_ext_and_mime(data: bytes) -> Tuple[str, str]:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png", "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg", "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp", "image/webp"
    return "jpg", "image/jpeg"


def _read_cached_tile(src: str, z: int, y: int, x: int) -> Optional[Tuple[bytes, str]]:
    base = TILE_CACHE_DIR / src / str(z) / str(y)
    for ext, mime in (("jpg", "image/jpeg"), ("png", "image/png")):
        p = base / f"{x}.{ext}"
        if p.is_file():
            try:
                return p.read_bytes(), mime
            except OSError:
                continue
    return None


def _write_cached_tile_atomic(src: str, z: int, y: int, x: int, data: bytes, ext: str) -> None:
    target_dir = TILE_CACHE_DIR / src / str(z) / str(y)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{x}.{ext}"
    tmp = target_dir / f".{x}.{ext}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    except OSError:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _fetch_upstream_tile(src: str, z: int, y: int, x: int) -> Optional[Tuple[bytes, str, str]]:
    """Fetch a single tile from upstream. Returns (bytes, ext, mime) or None."""
    url = TILE_UPSTREAMS[src].format(z=z, y=y, x=x)
    try:
        resp = _get_requests_session().get(url, timeout=(4.0, 8.0))
    except requests.RequestException:
        return None
    if resp.status_code != 200:
        return None
    data = resp.content
    if not data:
        return None
    ct = (resp.headers.get("Content-Type") or "").lower()
    if "html" in ct or "xml" in ct or "json" in ct or "text" in ct:
        return None
    ext, mime = _detect_image_ext_and_mime(data)
    if src == "ortho" and ext == "png" and len(data) < ORTHO_MIN_PNG_BYTES:
        return None
    return data, ext, mime


def fetch_tile_singleflight(src: str, z: int, y: int, x: int) -> Optional[Tuple[bytes, str]]:
    """Thread-safe, single-flight, disk-cached tile fetcher with ortho->sat fallback."""
    cached = _read_cached_tile(src, z, y, x)
    if cached is not None:
        return cached

    key = f"{src}/{z}/{y}/{x}"
    with _TILE_LOCK:
        event = _TILE_INFLIGHT.get(key)
        is_owner = event is None
        if is_owner:
            event = threading.Event()
            _TILE_INFLIGHT[key] = event

    if not is_owner:
        event.wait(timeout=15.0)
        return _read_cached_tile(src, z, y, x)

    try:
        # Double-check disk cache after winning ownership
        cached = _read_cached_tile(src, z, y, x)
        if cached is not None:
            return cached

        result = _fetch_upstream_tile(src, z, y, x)
        if result is None and src == "ortho":
            # Seamless fallback to Esri sat when ortho is missing or blank <1500 B PNG
            sat_cached = _read_cached_tile("sat", z, y, x)
            if sat_cached is not None:
                sat_bytes, sat_mime = sat_cached
                ext = "png" if sat_mime == "image/png" else "jpg"
                result = (sat_bytes, ext, sat_mime)
            else:
                sat_res = fetch_tile_singleflight("sat", z, y, x)
                if sat_res is not None:
                    sat_bytes, sat_mime = sat_res
                    ext = "png" if sat_mime == "image/png" else "jpg"
                    result = (sat_bytes, ext, sat_mime)

        if result is None:
            return None

        data, ext, mime = result
        _write_cached_tile_atomic(src, z, y, x, data, ext)
        return data, mime
    finally:
        with _TILE_LOCK:
            _TILE_INFLIGHT.pop(key, None)
            event.set()


class DualStackHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address, RequestHandlerClass, runtime: GraphRuntime, bind_v6: bool = True):
        self.runtime = runtime
        if bind_v6:
            self.address_family = socket.AF_INET6
        else:
            self.address_family = socket.AF_INET
        super().__init__(server_address, RequestHandlerClass)

    def server_bind(self):
        if self.address_family == socket.AF_INET6:
            try:
                self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            except OSError:
                pass
        super().server_bind()


class Missing50mHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Keep stdout concise; suppress noisy per-tile logs
        if args and isinstance(args[0], str) and "/api/tile/" in args[0]:
            return
        sys.stderr.write(f"[http] {self.address_string()} - {format % args}\n")

    def _send_bytes(
        self,
        body: bytes,
        content_type: str,
        status: int = 200,
        cache_control: str = "no-cache, no-store, must-revalidate",
        allow_gzip: bool = False,
    ) -> None:
        use_gzip = False
        if allow_gzip and len(body) > 1024:
            accept_enc = self.headers.get("Accept-Encoding") or ""
            if "gzip" in accept_enc.lower():
                body = gzip.compress(body, compresslevel=5)
                use_gzip = True

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", cache_control)
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, payload: Any, status: int = 200) -> None:
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        self._send_bytes(
            raw,
            "application/json; charset=utf-8",
            status=status,
            cache_control="no-cache, no-store, must-revalidate",
            allow_gzip=len(raw) > 4096,
        )

    def _send_error_json(self, status: int, message: str) -> None:
        self._send_json({"ok": False, "error": message}, status=status)

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        rt: GraphRuntime = self.server.runtime  # type: ignore[attr-defined]

        # 1. GET /api/health
        if path == "/api/health":
            self._send_json(rt.health())
            return

        # 2. GET /api/overview
        if path == "/api/overview":
            self._send_bytes(
                rt.overview_bytes,
                "application/json; charset=utf-8",
                status=200,
                cache_control="no-cache, no-store, must-revalidate",
                allow_gzip=True,
            )
            return

        # 3. GET /api/gap/<id>
        m_gap = GAP_PATH_RE.match(path)
        if m_gap:
            gap_id = m_gap.group(1)
            detail = rt.get_gap_detail(gap_id)
            if detail is None:
                self._send_error_json(HTTPStatus.NOT_FOUND, f"Unknown gap id: {gap_id}")
                return
            self._send_json(detail)
            return

        # 4. GET /api/area?lat=&lon=&radius=
        if path == "/api/area":
            try:
                lat = float(qs.get("lat", [""])[0])
                lon = float(qs.get("lon", [""])[0])
            except (ValueError, IndexError):
                self._send_error_json(HTTPStatus.BAD_REQUEST, "Valid numeric lat and lon are required")
                return
            if not (43.40 <= lat <= 44.00 and -79.80 <= lon <= -78.95):
                self._send_error_json(HTTPStatus.BAD_REQUEST, "Coordinates outside GTA study bounds")
                return
            try:
                radius = float(qs.get("radius", ["1650"])[0])
            except (ValueError, IndexError):
                radius = 1650.0
            self._send_json(rt.get_area(lat, lon, radius_m=radius))
            return

        # 5. GET /api/search?q=&limit=
        if path == "/api/search":
            q = qs.get("q", [""])[0]
            try:
                limit = int(qs.get("limit", ["20"])[0])
            except (ValueError, IndexError):
                limit = 20
            self._send_json(rt.search(q, limit=limit))
            return

        # 6. GET /api/tile/{src}/{z}/{y}/{x}
        m_tile = TILE_PATH_RE.match(path)
        if m_tile:
            src = m_tile.group(1)
            z = int(m_tile.group(2))
            y = int(m_tile.group(3))
            x = int(m_tile.group(4))
            if not is_tile_in_gta(z, y, x):
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    f"Tile {src}/{z}/{y}/{x} outside allowed zoom ({TILE_MIN_Z}..{TILE_MAX_Z}) or GTA bounds",
                )
                return
            tile = fetch_tile_singleflight(src, z, y, x)
            if tile is None:
                self._send_error_json(HTTPStatus.BAD_GATEWAY, "Tile upstream unavailable")
                return
            data, mime = tile
            self._send_bytes(
                data,
                mime,
                status=200,
                cache_control="public, max-age=86400",
                allow_gzip=False,
            )
            return

        # Reject unknown /api/* routes cleanly
        if path.startswith("/api/"):
            self._send_error_json(HTTPStatus.NOT_FOUND, f"Unknown API endpoint: {path}")
            return

        # Static file serving from web/
        self._serve_static(path)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        rt: GraphRuntime = self.server.runtime  # type: ignore[attr-defined]

        # 7. POST /api/evaluate-links
        if path == "/api/evaluate-links":
            try:
                content_len = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "Invalid Content-Length")
                return
            if content_len <= 0 or content_len > 256 * 1024:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "Request body missing or too large")
                return
            raw_body = self.rfile.read(content_len)
            try:
                body = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_error_json(HTTPStatus.BAD_REQUEST, "Invalid JSON payload")
                return
            if not isinstance(body, dict):
                self._send_error_json(HTTPStatus.BAD_REQUEST, "Expected JSON object")
                return
            center = body.get("center")
            links = body.get("links")
            if not isinstance(links, list):
                self._send_error_json(HTTPStatus.BAD_REQUEST, "Expected 'links' list")
                return
            if len(links) > 25:
                links = links[:25]
            try:
                result = rt.evaluate_links(center, links)
            except (KeyError, TypeError, ValueError) as exc:
                self._send_error_json(HTTPStatus.BAD_REQUEST, f"Invalid link coordinates: {exc}")
                return
            self._send_json(result)
            return

        self._send_error_json(HTTPStatus.NOT_FOUND, f"Unknown POST endpoint: {path}")

    def _serve_static(self, raw_path: str) -> None:
        rel = urllib.parse.unquote(raw_path).lstrip("/")
        if not rel or rel.endswith("/"):
            rel = rel + "index.html"
        web_root = WEB_DIR.resolve()
        candidate = (web_root / rel).resolve()
        try:
            candidate.relative_to(web_root)
        except ValueError:
            self._send_error_json(HTTPStatus.FORBIDDEN, "Forbidden")
            return
        if not candidate.is_file():
            self._send_error_json(HTTPStatus.NOT_FOUND, "Not found")
            return

        ext = candidate.suffix.lower()
        mime, _ = mimetypes.guess_type(str(candidate))
        if not mime:
            mime = "application/octet-stream"
        if mime.startswith("text/") or mime in ("application/javascript", "application/json", "image/svg+xml"):
            mime = f"{mime}; charset=utf-8"

        if ext in NO_CACHE_EXTS:
            cache_control = "no-cache, no-store, must-revalidate"
        elif ext in (".woff2", ".woff"):
            cache_control = "public, max-age=604800"
        else:
            cache_control = "public, max-age=3600"

        data = candidate.read_bytes()
        self._send_bytes(
            data,
            mime,
            status=200,
            cache_control=cache_control,
            allow_gzip=ext in (".html", ".js", ".mjs", ".css", ".json", ".svg"),
        )


def create_server(host: str = "::", port: int = 8979, root_dir: Path = ROOT_DIR) -> DualStackHTTPServer:
    runtime = GraphRuntime(root_dir)
    bind_v6 = ":" in host
    try:
        return DualStackHTTPServer((host, port), Missing50mHandler, runtime, bind_v6=bind_v6)
    except OSError:
        if bind_v6:
            return DualStackHTTPServer(("0.0.0.0", port), Missing50mHandler, runtime, bind_v6=False)
        raise


def main() -> None:
    parser = argparse.ArgumentParser(description="The Missing 50 Metres live HTTP server")
    parser.add_argument("--host", default="::", help="Bind host (default :: for dual-stack)")
    parser.add_argument("--port", type=int, default=8979, help="Bind port (default 8979)")
    args = parser.parse_args()

    TILE_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    server = create_server(host=args.host, port=args.port, root_dir=ROOT_DIR)
    host_display = f"[{args.host}]" if ":" in args.host else args.host
    print(f"[server] listening on http://{host_display}:{args.port} (web={WEB_DIR})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[server] shutting down", flush=True)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
