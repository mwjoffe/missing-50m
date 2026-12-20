// Canonical Toronto local equirectangular projection (matches pipeline & server)
export const LAT0 = 43.7000;
export const LON0 = -79.4000;
export const M_PER_DEG_LAT = 111132.0;
export const M_PER_DEG_LON = 111320.0 * Math.cos((LAT0 * Math.PI) / 180);
export const WALK_SPEED_MPS = 1.25; // 4.5 km/h (75 m/min -> 750 m = 10 min)

export function latLonToXY(lat, lon) {
  return [
    (lon - LON0) * M_PER_DEG_LON,
    (lat - LAT0) * M_PER_DEG_LAT,
  ];
}

export function xyToLatLon(x, y) {
  return {
    lat: LAT0 + y / M_PER_DEG_LAT,
    lon: LON0 + x / M_PER_DEG_LON,
  };
}

export function lonToTileX(lon, z) {
  return ((lon + 180) / 360) * Math.pow(2, z);
}

export function latToTileY(lat, z) {
  const rad = (lat * Math.PI) / 180;
  return (
    ((1 - Math.log(Math.tan(rad) + 1 / Math.cos(rad)) / Math.PI) / 2) *
    Math.pow(2, z)
  );
}

export function tileXToLon(x, z) {
  return (x / Math.pow(2, z)) * 360 - 180;
}

export function tileYToLat(y, z) {
  const n = Math.PI - (2 * Math.PI * y) / Math.pow(2, z);
  return (180 / Math.PI) * Math.atan(0.5 * (Math.exp(n) - Math.exp(-n)));
}

let _searchIndexPromise = null;
let _overviewPromise = null;

async function fetchJSON(url) {
  const res = await fetch(url, { headers: { Accept: "application/json" } });
  if (!res.ok) {
    throw new Error(`HTTP ${res.status} (${url}): ${res.statusText}`);
  }
  return res.json();
}

function getSearchIndex() {
  if (!_searchIndexPromise) {
    _searchIndexPromise = fetchJSON("./data/search_index.json").catch(() => []);
  }
  return _searchIndexPromise;
}

export const api = {
  health() {
    return Promise.resolve({ ok: true, graph_loaded: false, mode: "static-pages", gaps: 96 });
  },
  overview() {
    if (!_overviewPromise) _overviewPromise = fetchJSON("./data/overview.json");
    return _overviewPromise;
  },
  gap(id) {
    return fetchJSON(`./data/gaps/${encodeURIComponent(id)}.json`);
  },
  async area(lat, lon, radius = 1650) {
    // Static demo fallback: snap to nearest pre-computed gap bundle
    const overview = await api.overview();
    const [x, y] = latLonToXY(lat, lon);
    let best = null;
    let bestD = Infinity;
    for (const g of overview.gaps || []) {
      const gx = g.point_a?.x ?? 0;
      const gy = g.point_a?.y ?? 0;
      const d = (gx - x) ** 2 + (gy - y) ** 2;
      if (d < bestD) { bestD = d; best = g; }
    }
    if (!best) throw new Error("Static demo: no pre-computed sites available.");
    const detail = await api.gap(best.id);
    return {
      center: { lat, lon, x, y },
      radius_m: radius,
      local_layers: detail.local_layers,
      nearby_gaps: [best],
      destinations: detail.local_layers?.destinations || [],
    };
  },
  async search(q, limit = 16) {
    const query = String(q || "").trim().toLowerCase();
    const items = await getSearchIndex();
    if (!query) return { query, results: items.slice(0, limit) };
    const matches = [];
    for (const item of items) {
      const hay = `${item.title || ""} ${item.subtitle || ""}`.toLowerCase();
      const idx = hay.indexOf(query);
      if (idx !== -1) {
        matches.push({ item, score: (idx === 0 ? 0 : 10) + (item.type === "gap" ? 0 : 5) });
      }
    }
    matches.sort((a, b) => a.score - b.score);
    return { query, results: matches.slice(0, limit).map((m) => m.item) };
  },
  evaluateLinks() {
    return Promise.reject(
      new Error("Live Draw-a-Connection simulation requires the local Python server (github.com/mwjoffe/missing-50m). All 96 pre-computed sites work here.")
    );
  },
};
