// Pure-SVG interactive map stage, camera fly-to, <mask> walk-area diff, and slippy satellite tiles.
import {
  latLonToXY,
  xyToLatLon,
  lonToTileX,
  latToTileY,
  tileXToLon,
  tileYToLat,
} from "./api.js";

const SVG_NS = "http://www.w3.org/2000/svg";

function el(tag, attrs = {}) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v !== null && v !== undefined) node.setAttribute(k, String(v));
  }
  return node;
}

// Flexible geometry extractors so backend & pipeline shapes both work seamlessly.
// NOTE: SVG Y increases downward while local Toronto Y increases northward, so we invert Y (-y).
function ptsToPath(pts, close = false) {
  if (!Array.isArray(pts) || pts.length < 2) return "";
  let d = "";
  for (let i = 0; i < pts.length; i++) {
    const p = pts[i];
    if (!p || p.length < 2) continue;
    const x = p[0];
    const y = -p[1];
    d += (i === 0 ? "M" : "L") + x.toFixed(1) + "," + y.toFixed(1);
  }
  if (close && d) d += "Z";
  return d;
}

function getPolyline(item) {
  if (Array.isArray(item)) return item;
  return item?.pts || item?.coords || item?.line || null;
}

function getRings(item) {
  if (!item) return [];
  if (Array.isArray(item)) {
    if (item.length === 0) return [];
    if (typeof item[0]?.[0] === "number") return [item];
    return item;
  }
  if (Array.isArray(item.rings)) return item.rings;
  if (Array.isArray(item.ring)) return [item.ring];
  if (Array.isArray(item.polygon)) return [item.polygon];
  if (Array.isArray(item.coords)) return Array.isArray(item.coords[0]?.[0]) ? item.coords : [item.coords];
  return [];
}

function ringsToPath(item) {
  const rings = getRings(item);
  let d = "";
  for (const r of rings) {
    d += ptsToPath(r, true);
  }
  return d;
}

function isochroneToPath(iso, minutes = 10) {
  if (!iso) return "";
  if (Array.isArray(iso)) return ptsToPath(iso, true);
  const key = String(minutes);
  const poly = iso[key] || iso.polygon || iso["10"] || null;
  if (!poly || !poly.length) return "";
  if (typeof poly[0]?.[0] === "number") return ptsToPath(poly, true);
  return poly.map((r) => ptsToPath(r, true)).join("");
}

function getBounds(pts) {
  let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
  for (const p of pts) {
    if (!p || p.length < 2) continue;
    const x = p[0];
    const y = -p[1]; // SVG coords
    if (x < minX) minX = x;
    if (x > maxX) maxX = x;
    if (y < minY) minY = y;
    if (y > maxY) maxY = y;
  }
  return { minX, maxX, minY, maxY };
}

function clamp(v, lo, hi) {
  return Math.max(lo, Math.min(hi, v));
}

function chooseScale(metersPerPx) {
  const targetPx = 76;
  const raw = metersPerPx * targetPx;
  const steps = [25, 50, 100, 200, 250, 500, 1000, 2000, 5000, 10000];
  let best = steps[0];
  for (const s of steps) {
    if (s <= raw * 1.4) best = s;
  }
  const px = clamp(best / metersPerPx, 28, 120);
  const label = best >= 1000 ? `${best / 1000} km` : `${best} m`;
  return { px, label };
}

export class Missing50mMap {
  constructor(svgEl, stageEl, callbacks = {}) {
    this.svg = svgEl;
    this.stage = stageEl;
    this.cb = callbacks;

    this.g = {
      tiles: svgEl.querySelector("#layer-tiles"),
      satTint: svgEl.querySelector("#layer-sat-tint"),
      water: svgEl.querySelector("#layer-water"),
      parks: svgEl.querySelector("#layer-parks"),
      neighbourhoods: svgEl.querySelector("#layer-neighbourhoods"),
      buildings: svgEl.querySelector("#layer-buildings"),
      streets: svgEl.querySelector("#layer-streets"),
      pedestrian: svgEl.querySelector("#layer-pedestrian"),
      expressways: svgEl.querySelector("#layer-expressways"),
      rail: svgEl.querySelector("#layer-rail"),
      rapid: svgEl.querySelector("#layer-rapid"),
      walkArea: svgEl.querySelector("#layer-walk-area"),
      routes: svgEl.querySelector("#layer-routes"),
      customLinks: svgEl.querySelector("#layer-custom-links"),
      destinations: svgEl.querySelector("#layer-destinations"),
      gaps: svgEl.querySelector("#layer-gaps"),
      drawPreview: svgEl.querySelector("#layer-draw-preview"),
      maskCutout: svgEl.querySelector("#mask-before-cutout"),
    };

    this.scaleLineEl = document.getElementById("scale-line");
    this.scaleLabelEl = document.getElementById("scale-label");
    this.tooltipEl = document.getElementById("map-tooltip");

    // Camera in SVG local metres (y = -north_m)
    this.cam = { cx: -2500, cy: 5500, width: 32000 };
    this.viewport = { w: 960, h: 700 };
    this.lastObservedWidth = 0;
    this.lastObservedHeight = 0;
    this.rafId = null;
    this.tileDebounce = null;
    this.activeTileEls = new Map();

    // State references
    this.basemap = "map"; // "map" | "sat" | "ortho"
    this.mode = "site"; // "site" | "overview"
    this.shedMode = "after"; // "before" | "after"
    this.walkMinutes = 10;
    this.layersVisible = {
      walkArea: true,
      buildings: true,
      rail: true,
      parksWater: true,
      destinations: true,
      otherGaps: true,
    };

    this.overviewData = null;
    this.gapDetail = null;
    this.areaBundle = null;
    this.allGaps = [];
    this.activeGapId = null;
    this.unlockedList = [];

    // Draw state
    this.drawMode = false;
    this.pendingPointA = null;
    this.cursorXY = null;
    this.customLinks = [];
    this.customResult = null;

    // Pointer interaction (capture ONLY after > 4px drag threshold)
    this.pointer = {
      active: false,
      id: null,
      startX: 0,
      startY: 0,
      startCamX: 0,
      startCamY: 0,
      dragging: false,
      captured: false,
    };

    this._bindEvents();
    this._syncViewport();
    this.applyCamera();
  }

  _bindEvents() {
    // Guard ResizeObserver so mobile viewport height changes don't cancel fly-to animations
    this.resizeObserver = new ResizeObserver((entries) => {
      const rect = entries[0]?.contentRect;
      if (!rect || rect.width < 10 || rect.height < 10) return;
      const wChanged = Math.abs(rect.width - this.lastObservedWidth) > 2;
      const hChanged = Math.abs(rect.height - this.lastObservedHeight) > 2;
      this.viewport.w = rect.width;
      this.viewport.h = rect.height;
      this.lastObservedWidth = rect.width;
      this.lastObservedHeight = rect.height;

      const isMobile = window.innerWidth <= 768;
      if (isMobile && !wChanged && hChanged) {
        // Height-only change on mobile (browser chrome / keyboard) — keep animation alive
        this.applyCamera({ skipTiles: true });
        return;
      }
      this.applyCamera();
    });
    this.resizeObserver.observe(this.stage);

    this.svg.addEventListener("wheel", (e) => {
      e.preventDefault();
      this.cancelFly();
      const factor = e.deltaY > 0 ? 1.16 : 1 / 1.16;
      const pt = this.clientToSVG(e.clientX, e.clientY);
      const nextW = clamp(this.cam.width * factor, 180, 62000);
      const ratio = nextW / this.cam.width;
      this.cam.cx = pt.x - (pt.x - this.cam.cx) * ratio;
      this.cam.cy = pt.y - (pt.y - this.cam.cy) * ratio;
      this.cam.width = nextW;
      this.applyCamera();
    }, { passive: false });

    this.svg.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      this.pointer.active = true;
      this.pointer.id = e.pointerId;
      this.pointer.startX = e.clientX;
      this.pointer.startY = e.clientY;
      this.pointer.startCamX = this.cam.cx;
      this.pointer.startCamY = this.cam.cy;
      this.pointer.dragging = false;
      this.pointer.captured = false;
    });

    this.svg.addEventListener("pointermove", (e) => {
      const svgPt = this.clientToSVG(e.clientX, e.clientY);
      if (this.drawMode && this.pendingPointA) {
        this.cursorXY = [svgPt.x, -svgPt.y];
        this._renderDrawPreview();
      }

      if (!this.pointer.active || e.pointerId !== this.pointer.id) return;
      const dx = e.clientX - this.pointer.startX;
      const dy = e.clientY - this.pointer.startY;
      const dist = Math.hypot(dx, dy);

      // Capture pointer ONLY after exceeding 4 px threshold so SVG pin clicks work cleanly
      if (!this.pointer.dragging && dist > 4) {
        this.pointer.dragging = true;
        this.cancelFly();
        if (!this.pointer.captured) {
          try {
            this.svg.setPointerCapture(e.pointerId);
            this.pointer.captured = true;
          } catch {
            // ignore synthetic pointer events
          }
        }
      }

      if (this.pointer.dragging) {
        const mpp = this.cam.width / Math.max(1, this.viewport.w);
        this.cam.cx = this.pointer.startCamX - dx * mpp;
        this.cam.cy = this.pointer.startCamY - dy * mpp;
        this.applyCamera({ skipTiles: true });
      }
    });

    const endPointer = (e) => {
      if (!this.pointer.active || e.pointerId !== this.pointer.id) return;
      const wasDragging = this.pointer.dragging;
      if (this.pointer.captured) {
        try {
          this.svg.releasePointerCapture(e.pointerId);
        } catch {
          // ignore
        }
      }
      this.pointer.active = false;
      this.pointer.dragging = false;
      this.pointer.captured = false;

      if (wasDragging) {
        this._scheduleTiles();
        return;
      }

      // Click (not drag)
      if (this.drawMode) {
        const pt = this.clientToSVG(e.clientX, e.clientY);
        const xy = [pt.x, -pt.y];
        const ll = xyToLatLon(xy[0], xy[1]);
        this.cb.onDrawClick?.({ x: xy[0], y: xy[1], lat: ll.lat, lon: ll.lon });
      }
    };

    this.svg.addEventListener("pointerup", endPointer);
    this.svg.addEventListener("pointercancel", endPointer);
  }

  _syncViewport() {
    const rect = this.stage.getBoundingClientRect();
    if (rect.width >= 10 && rect.height >= 10) {
      this.viewport.w = rect.width;
      this.viewport.h = rect.height;
      this.lastObservedWidth = rect.width;
      this.lastObservedHeight = rect.height;
    }
  }

  clientToSVG(clientX, clientY) {
    const rect = this.stage.getBoundingClientRect();
    const vb = this.getViewBox();
    const nx = (clientX - rect.left) / Math.max(1, rect.width);
    const ny = (clientY - rect.top) / Math.max(1, rect.height);
    return {
      x: vb.x + nx * vb.w,
      y: vb.y + ny * vb.h,
    };
  }

  getViewBox() {
    const aspect = this.viewport.h / Math.max(1, this.viewport.w);
    const w = this.cam.width;
    const h = w * aspect;
    return {
      x: this.cam.cx - w / 2,
      y: this.cam.cy - h / 2,
      w,
      h,
    };
  }

  cancelFly() {
    if (this.rafId !== null) {
      cancelAnimationFrame(this.rafId);
      this.rafId = null;
    }
  }

  flyTo(targetCx, targetCy, targetWidth, durationMs = 460) {
    this.cancelFly();
    const start = { cx: this.cam.cx, cy: this.cam.cy, w: this.cam.width };
    const end = { cx: targetCx, cy: targetCy, w: clamp(targetWidth, 180, 62000) };
    const t0 = performance.now();

    const step = (now) => {
      const p = clamp((now - t0) / durationMs, 0, 1);
      const ease = 1 - Math.pow(1 - p, 3);
      this.cam.cx = start.cx + (end.cx - start.cx) * ease;
      this.cam.cy = start.cy + (end.cy - start.cy) * ease;
      this.cam.width = start.w + (end.w - start.w) * ease;
      this.applyCamera({ skipTiles: p < 1 });
      if (p < 1) {
        this.rafId = requestAnimationFrame(step);
      } else {
        this.rafId = null;
        this._scheduleTiles();
      }
    };
    this.rafId = requestAnimationFrame(step);
  }

  zoomBy(factor) {
    this.flyTo(this.cam.cx, this.cam.cy, this.cam.width * factor, 200);
  }

  fitOverview() {
    this.flyTo(-2200, 4200, 38000, 420);
  }

  fitActiveSite() {
    if (this.gapDetail?.detour_route) {
      const pts = getPolyline(this.gapDetail.detour_route) || [];
      const b = getBounds(pts);
      const extra = [];
      const sc = this.gapDetail.shortcut_line;
      if (sc?.coords) extra.push(...sc.coords);
      else if (Array.isArray(sc)) extra.push(...sc);
      const allPts = [...pts, ...extra];
      if (allPts.length >= 2) {
        const bb = getBounds(allPts);
        const spanX = Math.max(420, bb.maxX - bb.minX);
        const spanY = Math.max(420, bb.maxY - bb.minY);
        const aspect = this.viewport.h / Math.max(1, this.viewport.w);
        const width = Math.max(spanX * 1.95, (spanY * 1.95) / Math.max(0.4, aspect));
        this.flyTo((bb.minX + bb.maxX) / 2, (bb.minY + bb.maxY) / 2, clamp(width, 650, 4200), 460);
        return;
      }
      if (Number.isFinite(b.minX)) {
        this.flyTo((b.minX + b.maxX) / 2, (b.minY + b.maxY) / 2, 1400, 460);
      }
    }
  }

  applyCamera({ skipTiles = false } = {}) {
    const vb = this.getViewBox();
    this.svg.setAttribute("viewBox", `${vb.x.toFixed(1)} ${vb.y.toFixed(1)} ${vb.w.toFixed(1)} ${vb.h.toFixed(1)}`);

    const mpp = vb.w / Math.max(1, this.viewport.w);
    const sc = chooseScale(mpp);
    if (this.scaleLineEl) this.scaleLineEl.style.width = `${sc.px.toFixed(0)}px`;
    if (this.scaleLabelEl) this.scaleLabelEl.textContent = sc.label;

    this._rescalePins();

    if (!skipTiles) {
      this._scheduleTiles();
    }
  }

  _scheduleTiles() {
    if (this.tileDebounce) clearTimeout(this.tileDebounce);
    this.tileDebounce = setTimeout(() => this._renderTiles(), 40);
  }

  _renderTiles() {
    const isSat = this.basemap === "sat" || this.basemap === "ortho";
    this.stage.classList.toggle("is-sat", isSat);
    this.g.satTint.innerHTML = "";

    if (!isSat) {
      this.g.tiles.innerHTML = "";
      this.activeTileEls.clear();
      return;
    }

    const vb = this.getViewBox();
    const northWest = xyToLatLon(vb.x, -vb.y);
    const southEast = xyToLatLon(vb.x + vb.w, -(vb.y + vb.h));

    // Estimate Web Mercator zoom from meters-per-pixel
    const mpp = vb.w / Math.max(1, this.viewport.w);
    const rawZ = Math.log2((156543.03392 * Math.cos((43.7 * Math.PI) / 180)) / Math.max(0.05, mpp));
    const z = clamp(Math.round(rawZ), 11, 19);

    // At z <= 14, ALWAYS request sat even when 2025 Aerial 8 cm is selected; at z >= 15, request ortho
    const src = this.basemap === "ortho" && z >= 15 ? "ortho" : "sat";

    const xMin = Math.floor(lonToTileX(northWest.lon, z));
    const xMax = Math.floor(lonToTileX(southEast.lon, z));
    const yMin = Math.floor(latToTileY(northWest.lat, z));
    const yMax = Math.floor(latToTileY(southEast.lat, z));

    // Cap tile count to keep DOM lean
    if ((xMax - xMin + 1) * (yMax - yMin + 1) > 64) {
      return;
    }

    const needed = new Set();
    for (let tx = xMin; tx <= xMax; tx++) {
      for (let ty = yMin; ty <= yMax; ty++) {
        const key = `${src}/${z}/${ty}/${tx}`;
        needed.add(key);
        if (this.activeTileEls.has(key)) continue;

        const lonW = tileXToLon(tx, z);
        const lonE = tileXToLon(tx + 1, z);
        const latN = tileYToLat(ty, z);
        const latS = tileYToLat(ty + 1, z);
        const [x0, yN] = latLonToXY(latN, lonW);
        const [x1, yS] = latLonToXY(latS, lonE);

        const img = el("image", {
          href: `./api/tile/${src}/${z}/${ty}/${tx}`,
          x: x0.toFixed(1),
          y: (-yN).toFixed(1),
          width: (x1 - x0 + 0.6).toFixed(1),
          height: (yN - yS + 0.6).toFixed(1),
          preserveAspectRatio: "none",
          "data-tile": key,
        });
        this.g.tiles.appendChild(img);
        this.activeTileEls.set(key, img);
      }
    }

    // Remove out-of-view tiles
    for (const [k, node] of this.activeTileEls.entries()) {
      if (!needed.has(k)) {
        node.remove();
        this.activeTileEls.delete(k);
      }
    }

    // Slight darkening scrim for crisp vector contrast over imagery
    this.g.satTint.appendChild(
      el("rect", {
        x: (vb.x - vb.w * 0.2).toFixed(1),
        y: (vb.y - vb.h * 0.2).toFixed(1),
        width: (vb.w * 1.4).toFixed(1),
        height: (vb.h * 1.4).toFixed(1),
        fill: "#0F1115",
        opacity: "0.24",
        "pointer-events": "none",
      })
    );
  }

  setBasemap(mode) {
    this.basemap = mode;
    this._renderVectorStyles();
    this._renderTiles();
  }

  setMode(mode) {
    this.mode = mode;
    this._renderWalkArea();
    this._renderRoutes();
    this._renderDestinations();
    this._renderGapPins();
    this._renderVectorVisibility();
  }

  setShedOptions(shedMode, walkMinutes) {
    this.shedMode = shedMode;
    this.walkMinutes = walkMinutes;
    this._renderWalkArea();
  }

  setLayerVisibility(vis) {
    this.layersVisible = { ...vis };
    this._renderVectorVisibility();
  }

  setOverviewData(overview) {
    this.overviewData = overview;
    this.allGaps = overview?.gaps || [];
    this._renderOverviewLayers();
    this._renderGapPins();
  }

  setGapDetail(detail, unlockedList) {
    this.gapDetail = detail;
    this.areaBundle = null;
    this.activeGapId = detail?.gap?.id || null;
    this.unlockedList = unlockedList || [];
    this._renderLocalLayers(detail?.local_layers || null);
    this._renderWalkArea();
    this._renderRoutes();
    this._renderDestinations();
    this._renderGapPins();
    this._renderVectorVisibility();
  }

  setAreaBundle(bundle) {
    this.areaBundle = bundle;
    this._renderLocalLayers(bundle?.local_layers || null);
    this._renderVectorVisibility();
  }

  setDrawState({ drawMode, pendingPointA, customLinks, customResult, unlockedList }) {
    this.drawMode = !!drawMode;
    this.pendingPointA = pendingPointA || null;
    this.customLinks = customLinks || [];
    this.customResult = customResult || null;
    if (unlockedList) this.unlockedList = unlockedList;
    if (!this.pendingPointA) this.cursorXY = null;
    this.stage.classList.toggle("is-draw-mode", this.drawMode);
    this._renderCustomLinks();
    this._renderDrawPreview();
    this._renderWalkArea();
    this._renderDestinations();
  }

  _renderVectorVisibility() {
    const v = this.layersVisible;
    const isSat = this.basemap === "sat" || this.basemap === "ortho";
    this.g.walkArea.style.display = v.walkArea ? "" : "none";
    this.g.buildings.style.display = v.buildings && this.mode === "site" ? "" : "none";
    this.g.rail.style.display = v.rail ? "" : "none";
    this.g.parks.style.display = v.parksWater && !isSat ? "" : "none";
    this.g.water.style.display = v.parksWater && !isSat ? "" : "none";
    this.g.destinations.style.display = v.destinations && this.mode === "site" ? "" : "none";
    this.g.neighbourhoods.style.display = isSat ? "none" : "";
    this.g.streets.style.display = isSat ? "none" : "";
    this.g.pedestrian.style.display = isSat ? "none" : "";
    this.g.expressways.style.display = isSat ? "none" : "";
  }

  _renderVectorStyles() {
    this._renderVectorVisibility();
    const isSat = this.basemap === "sat" || this.basemap === "ortho";
    this.g.buildings.setAttribute("opacity", isSat ? "0.22" : "1");
    this.g.rail.setAttribute("opacity", isSat ? "0.7" : "1");
  }

  _renderOverviewLayers() {
    const layers = this.overviewData?.layers || {};
    const isSat = this.basemap === "sat" || this.basemap === "ortho";

    this.g.water.innerHTML = "";
    for (const w of layers.waterbodies || []) {
      const d = ringsToPath(w);
      if (d) {
        this.g.water.appendChild(
          el("path", { d, fill: "#DDE8F0", stroke: "#C2D3E0", "stroke-width": 8, "fill-rule": "evenodd" })
        );
      }
    }
    for (const r of layers.rivers || []) {
      const pts = getPolyline(r);
      const d = ptsToPath(pts);
      if (d) {
        this.g.water.appendChild(
          el("path", { d, fill: "none", stroke: "#C6D8E6", "stroke-width": 16, "stroke-linecap": "round" })
        );
      }
    }

    this.g.parks.innerHTML = "";
    for (const p of layers.parks || []) {
      const d = ringsToPath(p);
      if (d) {
        this.g.parks.appendChild(
          el("path", { d, fill: "#E6EFE7", stroke: "none", "fill-rule": "evenodd" })
        );
      }
    }

    this.g.neighbourhoods.innerHTML = "";
    for (const n of this.overviewData?.neighbourhoods || []) {
      const d = ringsToPath(n);
      if (d) {
        this.g.neighbourhoods.appendChild(
          el("path", { d, fill: "none", stroke: "#E4E7EC", "stroke-width": 16, "vector-effect": "non-scaling-stroke" })
        );
      }
    }

    this.g.expressways.innerHTML = "";
    for (const ex of layers.expressways || []) {
      const d = ptsToPath(getPolyline(ex));
      if (d) {
        this.g.expressways.appendChild(
          el("path", { d, fill: "none", stroke: "#D0D5DD", "stroke-width": 2.2, "vector-effect": "non-scaling-stroke" })
        );
      }
    }

    this.g.rail.innerHTML = "";
    for (const rl of layers.rail || []) {
      const d = ptsToPath(getPolyline(rl));
      if (d) {
        this.g.rail.appendChild(
          el("path", { d, fill: "none", stroke: "#98A2B3", "stroke-width": 1.1, "stroke-dasharray": "4 3", "vector-effect": "non-scaling-stroke" })
        );
      }
    }

    this.g.rapid.innerHTML = "";
    for (const rp of layers.rapid_lines || []) {
      const d = ptsToPath(getPolyline(rp));
      if (d) {
        this.g.rapid.appendChild(
          el("path", { d, fill: "none", stroke: "#667085", "stroke-width": 1.4, opacity: "0.55", "vector-effect": "non-scaling-stroke" })
        );
      }
    }

    this._renderVectorVisibility();
    if (isSat) this._renderTiles();
  }

  _renderLocalLayers(local) {
    this.g.buildings.innerHTML = "";
    this.g.streets.innerHTML = "";
    this.g.pedestrian.innerHTML = "";

    if (!local) return;

    // Combine local parks/water on top of overview if provided
    const bldgs = local.buildings || [];
    if (bldgs.length) {
      let bd = "";
      for (const b of bldgs) {
        const d = ringsToPath(b);
        if (d) bd += d;
      }
      if (bd) {
        this.g.buildings.appendChild(
          el("path", { d: bd, fill: "#EBEEF2", stroke: "#D5DAE1", "stroke-width": 0.6, "vector-effect": "non-scaling-stroke" })
        );
      }
    }

    const streets = local.streets || [];
    if (streets.length) {
      let sd = "";
      for (const s of streets) {
        const d = ptsToPath(getPolyline(s));
        if (d) sd += d;
      }
      if (sd) {
        this.g.streets.appendChild(
          el("path", { d: sd, fill: "none", stroke: "#FFFFFF", "stroke-width": 3.2, "stroke-linecap": "round", "vector-effect": "non-scaling-stroke" })
        );
        this.g.streets.appendChild(
          el("path", { d: sd, fill: "none", stroke: "#D5DAE1", "stroke-width": 0.9, "stroke-linecap": "round", "vector-effect": "non-scaling-stroke" })
        );
      }
    }

    const ped = local.pedestrian || local.pedestrian_paths || [];
    if (ped.length) {
      let pd = "";
      for (const p of ped) {
        const d = ptsToPath(getPolyline(p));
        if (d) pd += d;
      }
      if (pd) {
        this.g.pedestrian.appendChild(
          el("path", { d: pd, fill: "none", stroke: "#98A2B3", "stroke-width": 0.9, opacity: "0.75", "vector-effect": "non-scaling-stroke" })
        );
      }
    }
  }

  _renderWalkArea() {
    this.g.walkArea.innerHTML = "";
    this.g.maskCutout.setAttribute("d", "");

    if (this.mode !== "site" && !this.drawMode) return;

    const source = this.drawMode && this.customResult ? this.customResult : this.gapDetail;
    if (!source) return;

    const beforeD = isochroneToPath(source.before_isochrone, this.walkMinutes);
    const afterD = isochroneToPath(source.after_isochrone, this.walkMinutes);

    if (beforeD) {
      this.g.walkArea.appendChild(
        el("path", {
          d: beforeD,
          fill: this.basemap === "map" ? "rgba(82, 88, 102, 0.08)" : "rgba(255, 255, 255, 0.14)",
          stroke: this.basemap === "map" ? "rgba(82, 88, 102, 0.42)" : "rgba(255, 255, 255, 0.65)",
          "stroke-width": 1.2,
          "stroke-dasharray": "3 3",
          "vector-effect": "non-scaling-stroke",
          "fill-rule": "evenodd",
        })
      );
    }

    if (this.shedMode === "after" && afterD) {
      // Mask out the BEFORE polygon so newly unlocked area (after - before) stands out cleanly
      this.g.maskCutout.setAttribute("d", beforeD || "");
      this.g.walkArea.appendChild(
        el("path", {
          d: afterD,
          fill: this.basemap === "map" ? "rgba(15, 118, 110, 0.22)" : "rgba(15, 118, 110, 0.34)",
          stroke: "none",
          mask: "url(#mask-new-walk)",
          "fill-rule": "evenodd",
        })
      );
      this.g.walkArea.appendChild(
        el("path", {
          d: afterD,
          fill: "none",
          stroke: "#0F766E",
          "stroke-width": 1.5,
          opacity: "0.85",
          "vector-effect": "non-scaling-stroke",
        })
      );
    }
  }

  _renderRoutes() {
    this.g.routes.innerHTML = "";
    if (this.mode !== "site" || !this.gapDetail) return;

    const detourPts = getPolyline(this.gapDetail.detour_route);
    if (detourPts && detourPts.length >= 2) {
      const d = ptsToPath(detourPts);
      this.g.routes.appendChild(
        el("path", {
          d,
          fill: "none",
          stroke: "#FFFFFF",
          "stroke-width": 6,
          "stroke-linecap": "round",
          "stroke-linejoin": "round",
          opacity: "0.9",
          "vector-effect": "non-scaling-stroke",
        })
      );
      this.g.routes.appendChild(
        el("path", {
          d,
          fill: "none",
          stroke: "#E04420",
          "stroke-width": 3.2,
          "stroke-linecap": "round",
          "stroke-linejoin": "round",
          "vector-effect": "non-scaling-stroke",
        })
      );
    }

    const sc = this.gapDetail.shortcut_line;
    const scPts = Array.isArray(sc) ? sc : sc?.coords || (sc?.a && sc?.b ? [sc.a, sc.b] : null);
    if (scPts && scPts.length >= 2) {
      const sd = ptsToPath(scPts);
      this.g.routes.appendChild(
        el("path", {
          d: sd,
          fill: "none",
          stroke: "#FFFFFF",
          "stroke-width": 7,
          "stroke-linecap": "round",
          opacity: "0.95",
          "vector-effect": "non-scaling-stroke",
        })
      );
      this.g.routes.appendChild(
        el("path", {
          d: sd,
          fill: "none",
          stroke: "#0F766E",
          "stroke-width": 3.6,
          "stroke-linecap": "round",
          "stroke-dasharray": "6 4",
          "vector-effect": "non-scaling-stroke",
        })
      );

      // Endpoint A / B markers
      const labels = ["A", "B"];
      for (let i = 0; i < 2; i++) {
        const pt = scPts[i];
        const g = el("g", {
          class: "svg-endpoint",
          "data-x": pt[0],
          "data-y": -pt[1],
        });
        g.appendChild(el("circle", { r: 8, fill: "#0F766E", stroke: "#FFFFFF", "stroke-width": 2 }));
        const t = el("text", {
          "text-anchor": "middle",
          "dominant-baseline": "central",
          fill: "#FFFFFF",
          "font-family": "JetBrains Mono, monospace",
          "font-size": 9,
          "font-weight": 600,
        });
        t.textContent = labels[i];
        g.appendChild(t);
        this.g.routes.appendChild(g);
      }
      this._rescalePins();
    }
  }

  _renderCustomLinks() {
    this.g.customLinks.innerHTML = "";
    const links = this.customResult?.links || [];
    for (const lk of links) {
      const a = lk.a;
      const b = lk.b;
      if (!a || !b) continue;
      const color = lk.status === "blocked" ? "#E04420" : lk.status === "caution" ? "#B45309" : "#0F766E";

      if (lk.detour_route && lk.detour_route.length >= 2) {
        this.g.customLinks.appendChild(
          el("path", {
            d: ptsToPath(lk.detour_route),
            fill: "none",
            stroke: "#E04420",
            "stroke-width": 2.4,
            opacity: "0.85",
            "vector-effect": "non-scaling-stroke",
          })
        );
      }

      const sd = ptsToPath([[a.x, a.y], [b.x, b.y]]);
      this.g.customLinks.appendChild(
        el("path", {
          d: sd,
          fill: "none",
          stroke: "#FFFFFF",
          "stroke-width": 6,
          "stroke-linecap": "round",
          "vector-effect": "non-scaling-stroke",
        })
      );
      this.g.customLinks.appendChild(
        el("path", {
          d: sd,
          fill: "none",
          stroke: color,
          "stroke-width": 3.2,
          "stroke-linecap": "round",
          "stroke-dasharray": lk.feasible === false ? "4 3" : "none",
          "vector-effect": "non-scaling-stroke",
        })
      );

      for (const end of [a, b]) {
        const g = el("g", { class: "svg-endpoint", "data-x": end.x, "data-y": -end.y });
        g.appendChild(el("circle", { r: 5.5, fill: color, stroke: "#FFFFFF", "stroke-width": 1.6 }));
        this.g.customLinks.appendChild(g);
      }
    }
    this._rescalePins();
  }

  _renderDrawPreview() {
    this.g.drawPreview.innerHTML = "";
    if (!this.drawMode || !this.pendingPointA) return;
    const a = this.pendingPointA;
    if (this.cursorXY) {
      this.g.drawPreview.appendChild(
        el("line", {
          x1: a.x,
          y1: -a.y,
          x2: this.cursorXY[0],
          y2: -this.cursorXY[1],
          stroke: "#0F766E",
          "stroke-width": 2,
          "stroke-dasharray": "4 3",
          "vector-effect": "non-scaling-stroke",
        })
      );
    }
    const g = el("g", { class: "svg-endpoint", "data-x": a.x, "data-y": -a.y });
    g.appendChild(el("circle", { r: 6.5, fill: "#0F766E", stroke: "#FFFFFF", "stroke-width": 2 }));
    this.g.drawPreview.appendChild(g);
    this._rescalePins();
  }

  _renderDestinations() {
    this.g.destinations.innerHTML = "";
    if (this.mode !== "site" && !this.drawMode) return;
    for (const d of this.unlockedList) {
      if (typeof d.x !== "number" || typeof d.y !== "number") continue;
      const g = el("g", {
        class: "svg-dest-pin",
        "data-x": d.x,
        "data-y": -d.y,
      });
      const color = d.category === "ttc" ? "#0F766E" : d.category === "park" ? "#15803D" : d.category === "school" ? "#0F1115" : "#525866";
      g.appendChild(el("rect", { x: -4.5, y: -4.5, width: 9, height: 9, rx: 1.5, fill: color, stroke: "#FFFFFF", "stroke-width": 1.4 }));
      g.addEventListener("pointerenter", () => this._showTooltip(d.x, -d.y, d.name, `${d.category.toUpperCase()} · ${d.before_min.toFixed(1)}m → ${d.after_min.toFixed(1)}m`));
      g.addEventListener("pointerleave", () => this._hideTooltip());
      this.g.destinations.appendChild(g);
    }
    this._rescalePins();
  }

  _renderGapPins() {
    this.g.gaps.innerHTML = "";
    const showOthers = this.mode === "overview" || this.layersVisible.otherGaps;
    if (!showOthers) return;

    for (const gItem of this.allGaps) {
      const a = gItem.point_a;
      const b = gItem.point_b;
      const x = a && b ? (a.x + b.x) / 2 : a?.x ?? gItem.x;
      const y = a && b ? (a.y + b.y) / 2 : a?.y ?? gItem.y;
      if (typeof x !== "number" || typeof y !== "number") continue;

      const isActive = gItem.id === this.activeGapId;
      if (this.mode === "site" && isActive) continue; // drawn as A/B shortcut endpoints

      const pin = el("g", {
        class: "svg-gap-pin",
        "data-x": x,
        "data-y": -y,
        "data-gap-id": gItem.id,
      });

      const fill = isActive ? "#E04420" : gItem.is_quick_win ? "#0F766E" : "#0F1115";
      const r = this.mode === "overview" ? (isActive ? 7.5 : 5) : 4.5;
      pin.appendChild(
        el("circle", {
          class: "pin-dot",
          r,
          fill,
          stroke: "#FFFFFF",
          "stroke-width": isActive ? 2 : 1.3,
        })
      );

      pin.addEventListener("pointerenter", () => {
        const rk = String(gItem.rank || 0).padStart(2, "0");
        this._showTooltip(x, -y, `RANK ${rk} · ${gItem.title}`, `${Math.round(gItem.gap_m)} m gap → ${Math.round(gItem.detour_m)} m detour`);
      });
      pin.addEventListener("pointerleave", () => this._hideTooltip());
      pin.addEventListener("click", (e) => {
        if (this.drawMode) return;
        e.stopPropagation();
        this.cb.onGapPinClick?.(gItem.id);
      });

      this.g.gaps.appendChild(pin);
    }
    this._rescalePins();
  }

  _rescalePins() {
    const mpp = this.cam.width / Math.max(1, this.viewport.w);
    const apply = (selector) => {
      const nodes = this.svg.querySelectorAll(selector);
      for (const n of nodes) {
        const x = Number(n.getAttribute("data-x"));
        const y = Number(n.getAttribute("data-y"));
        n.setAttribute("transform", `translate(${x.toFixed(1)} ${y.toFixed(1)}) scale(${mpp.toFixed(4)})`);
      }
    };
    apply(".svg-gap-pin");
    apply(".svg-dest-pin");
    apply(".svg-endpoint");
  }

  _showTooltip(svgX, svgY, title, monoSub) {
    const vb = this.getViewBox();
    const px = ((svgX - vb.x) / vb.w) * this.viewport.w;
    const py = ((svgY - vb.y) / vb.h) * this.viewport.h;
    this.tooltipEl.innerHTML = "";
    const t = document.createElement("div");
    t.textContent = title;
    const s = document.createElement("div");
    s.className = "map-tooltip-mono";
    s.textContent = monoSub;
    this.tooltipEl.append(t, s);
    this.tooltipEl.style.left = `${px}px`;
    this.tooltipEl.style.top = `${py}px`;
    this.tooltipEl.hidden = false;
  }

  _hideTooltip() {
    this.tooltipEl.hidden = true;
  }
}
