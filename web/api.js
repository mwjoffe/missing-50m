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

// Web Mercator helpers for pure-SVG slippy tile layer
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

// Relative fetch wrapper — strictly relative ./api/... paths
async function fetchJSON(url, options = {}) {
  const res = await fetch(url, {
    ...options,
    headers: {
      Accept: "application/json",
      ...(options.headers || {}),
    },
  });
  if (!res.ok) {
    let detail = "";
    try {
      const body = await res.json();
      detail = body.error || body.message || "";
    } catch {
      detail = res.statusText;
    }
    throw new Error(`HTTP ${res.status} (${url})${detail ? `: ${detail}` : ""}`);
  }
  return res.json();
}

export const api = {
  health() {
    return fetchJSON("./api/health");
  },
  overview() {
    return fetchJSON("./api/overview");
  },
  gap(id) {
    return fetchJSON(`./api/gap/${encodeURIComponent(id)}`);
  },
  area(lat, lon, radius = 1650) {
    const qs = new URLSearchParams({
      lat: String(lat),
      lon: String(lon),
      radius: String(radius),
    });
    return fetchJSON(`./api/area?${qs.toString()}`);
  },
  search(q, limit = 16) {
    const qs = new URLSearchParams({ q: String(q || ""), limit: String(limit) });
    return fetchJSON(`./api/search?${qs.toString()}`);
  },
  evaluateLinks(center, links) {
    return fetchJSON("./api/evaluate-links", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ center, links }),
    });
  },
};
