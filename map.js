// Pure-SVG interactive map stage, camera fly-to, network walk-shed <mask>, street hierarchy, labels, and slippy satellite tiles.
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

// Flexible geometry extractors — supports pipeline `pts`/`rings`/`ring` AND backend `xy`.
// SVG Y increases downward while local Toronto Y increases northward, so we invert Y (-y).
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

function segsToPath(segs) {
  if (!Array.isArray(segs) || !segs.length) return "";
  let d = "";
  for (let i = 0; i < segs.length; i++) {
    const s = segs[i];
    if (!s || s.length < 4) continue;
    d += `M${s[0].toFixed(1)},${(-s[1]).toFixed(1)}L${s[2].toFixed(1)},${(-s[3]).toFixed(1)}`;
  }
  return d;
}

function getPolyline(item) {
  if (Array.isArray(item)) return item;
  return item?.xy || item?.pts || item?.coords || item?.line || null;
}

function getRings(item) {
  if (!item) return [];
  if (Array.isArray(item)) {
    if (item.length === 0) return [];
    if (typeof item[0]?.[0] === "number") return [item];
    return item;
  }
  if (Array.isArray(item.xy)) {
    if (item.xy.length === 0) return [];
    return typeof item.xy[0]?.[0] === "number" ? [item.xy] : item.xy;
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
    const y = -p[1];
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

function streetTier(cls) {
  const c = String(cls || "").toLowerCase();
  if (c.includes("major arterial") || c.includes("expressway")) return "major";
  if (c.includes("minor arterial") || c.includes("collector") || c.includes("busway")) return "collector";
  if (c.includes("local") || c.includes("access") || c.includes("pending") || c === "") return "local";
  if (c.includes("laneway") || c.includes("trail") || c.includes("walkway") || c.includes("path")) return "minor";
  return "skip";
}

function cleanStreetName(name) {
  return String(name || "")
    .replace(/\s+/g, " ")
    .trim();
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
      streetLabels: svgEl.querySelector("#layer-street-labels"),
      routes: svgEl.querySelector("#layer-routes"),
      customLinks: svgEl.querySelector("#layer-custom-links"),
      destinations: svgEl.querySelector("#layer-destinations"),
      gaps: svgEl.querySelector("#layer-gaps"),
      drawPreview: svgEl.querySelector("#layer-draw-preview"),
      maskCutout: svgEl.querySelector("#mask-before-cutout"),
      maskLinesCutout: svgEl.querySelector("#mask-before-lines-cutout"),
    };

    this.scaleLineEl = document.getElementById("scale-line");
    this.scaleLabelEl = document.getElementById("scale-label");
    this.tooltipEl = document.getElementById("map-tooltip");
    this.legendSiteEl = document.getElementById("legend-site");
    this.legendOverviewEl = document.getElementById("legend-overview");

    // Camera in SVG local metres (y = -north_m)
    this.cam = { cx: -2500, cy: 5500, width: 32000 };
    this.viewport = { w: 960, h: 700 };
    this.lastObservedWidth = 0;
    this.lastObservedHeight = 0;
    this.rafId = null;
    this.tileDebounce = null;
    this.labelDebounce = null;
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
    this.activeLocal = null;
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
        this._scheduleLabels();
        return;
      }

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
        this._scheduleLabels();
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
      const extra = [];
      const sc = this.gapDetail.shortcut_line;
      if (sc?.coords) extra.push(...sc.coords);
      else if (Array.isArray(sc)) extra.push(...sc);
      const allPts = [...pts, ...extra];
      if (allPts.length >= 2) {
        const bb = getBounds(allPts);
        const spanX = Math.max(460, bb.maxX - bb.minX);
        const spanY = Math.max(460, bb.maxY - bb.minY);
        const aspect = this.viewport.h / Math.max(1, this.viewport.w);
        const width = Math.max(spanX * 2.25, (spanY * 2.15) / Math.max(0.4, aspect));
        this.flyTo((bb.minX + bb.maxX) / 2, (bb.minY + bb.maxY) / 2, clamp(width, 750, 4200), 460);
        return;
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
    this._renderRoutes(); // keep A/B label offsets crisp at current zoom

    if (!skipTiles) {
      this._scheduleTiles();
      this._scheduleLabels();
    }
  }

  _scheduleTiles() {
    if (this.tileDebounce) clearTimeout(this.tileDebounce);
    this.tileDebounce = setTimeout(() => this._renderTiles(), 40);
  }

  _scheduleLabels() {
    if (this.labelDebounce) clearTimeout(this.labelDebounce);
    this.labelDebounce = setTimeout(() => this._renderStreetLabels(), 60);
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

    const mpp = vb.w / Math.max(1, this.viewport.w);
    const rawZ = Math.log2((156543.03392 * Math.cos((43.7 * Math.PI) / 180)) / Math.max(0.05, mpp));
    const z = clamp(Math.round(rawZ), 11, 19);

    // At z <= 14, request sat even when 2025 Aerial 8 cm is selected; at z >= 15, request ortho
    const src = this.basemap === "ortho" && z >= 15 ? "ortho" : "sat";

    const xMin = Math.floor(lonToTileX(northWest.lon, z));
    const xMax = Math.floor(lonToTileX(southEast.lon, z));
    const yMin = Math.floor(latToTileY(northWest.lat, z));
    const yMax = Math.floor(latToTileY(southEast.lat, z));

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
          href: src === "ortho" && z >= 15
            ? `https://gis.toronto.ca/arcgis/rest/services/basemap/cot_ortho_2025_color_8cm/MapServer/tile/${z}/${ty}/${tx}`
            : `https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/${z}/${ty}/${tx}`,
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

    for (const [k, node] of this.activeTileEls.entries()) {
      if (!needed.has(k)) {
        node.remove();
        this.activeTileEls.delete(k);
      }
    }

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
    this._renderStreetLabels();
  }

  setMode(mode) {
    this.mode = mode;
    if (this.legendSiteEl) this.legendSiteEl.hidden = mode === "overview";
    if (this.legendOverviewEl) this.legendOverviewEl.hidden = mode !== "overview";
    this._renderWalkArea();
    this._renderRoutes();
    this._renderDestinations();
    this._renderGapPins();
    this._renderVectorVisibility();
    this._renderStreetLabels();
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
    this.activeLocal = detail?.local_layers || null;
    this.activeGapId = detail?.gap?.id || null;
    this.unlockedList = unlockedList || [];
    this._renderLocalLayers(this.activeLocal);
    this._renderWalkArea();
    this._renderRoutes();
    this._renderDestinations();
    this._renderGapPins();
    this._renderVectorVisibility();
    this._renderStreetLabels();
  }

  setAreaBundle(bundle) {
    this.areaBundle = bundle;
    this.activeLocal = bundle?.local_layers || null;
    this._renderLocalLayers(this.activeLocal);
    this._renderVectorVisibility();
    this._renderStreetLabels();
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
    this.g.streets.style.display = !isSat && this.mode === "site" ? "" : "none";
    this.g.pedestrian.style.display = !isSat && this.mode === "site" ? "" : "none";
    this.g.streetLabels.style.display = this.mode === "site" ? "" : "none";
    this.g.expressways.style.display = isSat ? "none" : "";
  }

  _renderVectorStyles() {
    this._renderVectorVisibility();
    const isSat = this.basemap === "sat" || this.basemap === "ortho";
    this.g.buildings.setAttribute("opacity", isSat ? "0.22" : "1");
    this.g.rail.setAttribute("opacity", isSat ? "0.75" : "1");
  }

  _renderOverviewLayers() {
    const layers = this.overviewData?.layers || {};
    const isSat = this.basemap === "sat" || this.basemap === "ortho";

    this.g.water.innerHTML = "";
    for (const w of layers.waterbodies || []) {
      const d = ringsToPath(w);
      if (d) {
        this.g.water.appendChild(
          el("path", { d, fill: "#D9E6F0", stroke: "#BDD0DF", "stroke-width": 8, "fill-rule": "evenodd" })
        );
      }
    }
    for (const r of layers.rivers || []) {
      const d = ptsToPath(getPolyline(r));
      if (d) {
        this.g.water.appendChild(
          el("path", { d, fill: "none", stroke: "#C2D5E4", "stroke-width": 16, "stroke-linecap": "round" })
        );
      }
    }

    this.g.parks.innerHTML = "";
    for (const p of layers.parks || []) {
      const d = ringsToPath(p);
      if (d) {
        this.g.parks.appendChild(
          el("path", { d, fill: "#E3EDE3", stroke: "none", "fill-rule": "evenodd" })
        );
      }
    }

    this.g.neighbourhoods.innerHTML = "";
    for (const n of this.overviewData?.neighbourhoods || []) {
      const d = ringsToPath(n);
      if (d) {
        this.g.neighbourhoods.appendChild(
          el("path", { d, fill: "none", stroke: "#DFE4EB", "stroke-width": 1, "vector-effect": "non-scaling-stroke" })
        );
      }
    }

    this.g.expressways.innerHTML = "";
    for (const ex of layers.expressways || []) {
      const d = ptsToPath(getPolyline(ex));
      if (d) {
        this.g.expressways.appendChild(
          el("path", { d, fill: "none", stroke: "#C7CFD9", "stroke-width": 2.4, "vector-effect": "non-scaling-stroke" })
        );
      }
    }

    this.g.rail.innerHTML = "";
    for (const rl of layers.rail || []) {
      const d = ptsToPath(getPolyline(rl));
      if (d) {
        this.g.rail.appendChild(
          el("path", { d, fill: "none", stroke: "#98A2B3", "stroke-width": 1.15, "stroke-dasharray": "4 3", "vector-effect": "non-scaling-stroke" })
        );
      }
    }

    this.g.rapid.innerHTML = "";
    for (const rp of layers.rapid_lines || []) {
      const d = ptsToPath(getPolyline(rp));
      if (d) {
        this.g.rapid.appendChild(
          el("path", { d, fill: "none", stroke: "#667085", "stroke-width": 1.4, opacity: "0.45", "vector-effect": "non-scaling-stroke" })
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

    // 1. Soft architectural building massing shaded subtly by height (h)
    const bldgs = local.buildings || [];
    if (bldgs.length) {
      let dLow = "";
      let dMid = "";
      let dTall = "";
      for (const b of bldgs) {
        const d = ringsToPath(b);
        if (!d) continue;
        const h = Number(b?.h || 0);
        if (h >= 18) dTall += d;
        else if (h >= 10) dMid += d;
        else dLow += d;
      }
      if (dLow) {
        this.g.buildings.appendChild(
          el("path", { d: dLow, fill: "#EBEEF2", stroke: "#DAE0E8", "stroke-width": 0.45, "vector-effect": "non-scaling-stroke" })
        );
      }
      if (dMid) {
        this.g.buildings.appendChild(
          el("path", { d: dMid, fill: "#E1E6ED", stroke: "#CFD7E1", "stroke-width": 0.55, "vector-effect": "non-scaling-stroke" })
        );
      }
      if (dTall) {
        this.g.buildings.appendChild(
          el("path", { d: dTall, fill: "#D4DCE5", stroke: "#BFC9D6", "stroke-width": 0.65, "vector-effect": "non-scaling-stroke" })
        );
      }
    }

    // 2. Proper street hierarchy (arterials heavier, collectors medium, locals crisp white+casing, laneways faint)
    const streets = local.streets || [];
    if (streets.length) {
      let dMajor = "";
      let dCollector = "";
      let dLocal = "";
      let dMinor = "";
      for (const s of streets) {
        const tier = streetTier(s?.cls);
        if (tier === "skip") continue;
        const d = ptsToPath(getPolyline(s));
        if (!d) continue;
        if (tier === "major") dMajor += d;
        else if (tier === "collector") dCollector += d;
        else if (tier === "local") dLocal += d;
        else dMinor += d;
      }

      if (dMinor) {
        this.g.streets.appendChild(
          el("path", { d: dMinor, fill: "none", stroke: "#D4DBE4", "stroke-width": 0.8, "stroke-linecap": "round", opacity: "0.7", "vector-effect": "non-scaling-stroke" })
        );
      }
      if (dLocal) {
        this.g.streets.appendChild(
          el("path", { d: dLocal, fill: "none", stroke: "#CDD5DF", "stroke-width": 2.9, "stroke-linecap": "round", "vector-effect": "non-scaling-stroke" })
        );
        this.g.streets.appendChild(
          el("path", { d: dLocal, fill: "none", stroke: "#FFFFFF", "stroke-width": 1.7, "stroke-linecap": "round", "vector-effect": "non-scaling-stroke" })
        );
      }
      if (dCollector) {
        this.g.streets.appendChild(
          el("path", { d: dCollector, fill: "none", stroke: "#BEC8D5", "stroke-width": 4.4, "stroke-linecap": "round", "vector-effect": "non-scaling-stroke" })
        );
        this.g.streets.appendChild(
          el("path", { d: dCollector, fill: "none", stroke: "#FFFFFF", "stroke-width": 2.8, "stroke-linecap": "round", "vector-effect": "non-scaling-stroke" })
        );
      }
      if (dMajor) {
        this.g.streets.appendChild(
          el("path", { d: dMajor, fill: "none", stroke: "#AEB9C7", "stroke-width": 6.4, "stroke-linecap": "round", "vector-effect": "non-scaling-stroke" })
        );
        this.g.streets.appendChild(
          el("path", { d: dMajor, fill: "none", stroke: "#F9FAFC", "stroke-width": 4.4, "stroke-linecap": "round", "vector-effect": "non-scaling-stroke" })
        );
      }
    }

    // 3. Pedestrian network sidewalks/trails (subtle hairline so routes stand out cleanly)
    const ped = local.pedestrian || local.pedestrian_paths || [];
    if (ped.length) {
      let pd = "";
      for (const p of ped) {
        const d = ptsToPath(getPolyline(p));
        if (d) pd += d;
      }
      if (pd) {
        this.g.pedestrian.appendChild(
          el("path", { d: pd, fill: "none", stroke: "#9AA4B2", "stroke-width": 0.65, opacity: "0.42", "vector-effect": "non-scaling-stroke" })
        );
      }
    }
  }

  _renderStreetLabels() {
    this.g.streetLabels.innerHTML = "";
    if (this.mode !== "site" || !this.activeLocal?.streets?.length) return;

    const vb = this.getViewBox();
    const mpp = vb.w / Math.max(1, this.viewport.w);
    // Show street labels only at site zoom levels
    if (mpp > 3.6) return;

    const isSat = this.basemap === "sat" || this.basemap === "ortho";
    const candidates = [];
    const pad = 40;

    for (const s of this.activeLocal.streets) {
      const name = cleanStreetName(s?.name);
      if (!name || name.length < 3) continue;
      const tier = streetTier(s?.cls);
      if (tier === "skip" || tier === "minor") continue;
      if (mpp > 1.8 && tier === "local") continue;

      const pts = getPolyline(s);
      if (!pts || pts.length < 2) continue;

      // Pick longest visible segment of this street
      let bestLen = 0;
      let bestSeg = null;
      for (let i = 0; i < pts.length - 1; i++) {
        const x1 = pts[i][0];
        const y1 = -pts[i][1];
        const x2 = pts[i + 1][0];
        const y2 = -pts[i + 1][1];
        const mx = (x1 + x2) / 2;
        const my = (y1 + y2) / 2;
        if (mx < vb.x - pad || mx > vb.x + vb.w + pad || my < vb.y - pad || my > vb.y + vb.h + pad) continue;
        const len = Math.hypot(x2 - x1, y2 - y1);
        if (len > bestLen) {
          bestLen = len;
          bestSeg = { x1, y1, x2, y2, mx, my, len };
        }
      }
      if (!bestSeg || bestSeg.len / mpp < 52) continue;

      const priority = tier === "major" ? 3 : tier === "collector" ? 2 : 1;
      candidates.push({ name, tier, priority, ...bestSeg });
    }

    candidates.sort((a, b) => b.priority - a.priority || b.len - a.len);

    const usedNames = new Set();
    const placedBoxes = [];
    const maxLabels = 22;
    let placedLabels = 0;

    // Reserve screen boxes for destination markers & shortcut A/B pins so labels never run under them
    for (const d of this.unlockedList || []) {
      if (typeof d.x !== "number" || typeof d.y !== "number") continue;
      const sx = ((d.x - vb.x) / vb.w) * this.viewport.w;
      const sy = ((-d.y - vb.y) / vb.h) * this.viewport.h;
      if (sx < -20 || sx > this.viewport.w + 20 || sy < -20 || sy > this.viewport.h + 20) continue;
      placedBoxes.push({ sx, sy, halfW: 12, halfH: 12 });
    }
    const sc = this.gapDetail?.shortcut_line;
    const scPts = Array.isArray(sc) ? sc : sc?.coords || (sc?.a && sc?.b ? [sc.a, sc.b] : null);
    if (scPts && scPts.length >= 2) {
      for (const pt of [scPts[0], scPts[scPts.length - 1]]) {
        const sx = ((pt[0] - vb.x) / vb.w) * this.viewport.w;
        const sy = ((-pt[1] - vb.y) / vb.h) * this.viewport.h;
        placedBoxes.push({ sx, sy, halfW: 26, halfH: 26 });
      }
    }

    for (const c of candidates) {
      if (placedLabels >= maxLabels) break;
      if (usedNames.has(c.name)) continue;

      const fontSizePx = c.tier === "major" ? 10.5 : c.tier === "collector" ? 9.5 : 8.5;
      const sx = ((c.mx - vb.x) / vb.w) * this.viewport.w;
      const sy = ((c.my - vb.y) / vb.h) * this.viewport.h;
      const halfW = (c.name.length * fontSizePx * 0.34) + 8;
      const halfH = fontSizePx * 0.9 + 5;

      // Keep clear of map edges & bottom scale/legend
      if (sx < 40 || sx > this.viewport.w - 48 || sy < 24 || sy > this.viewport.h - 46) continue;

      let collides = false;
      for (const b of placedBoxes) {
        if (Math.abs(sx - b.sx) < halfW + b.halfW && Math.abs(sy - b.sy) < halfH + b.halfH) {
          collides = true;
          break;
        }
      }
      if (collides) continue;

      let angle = (Math.atan2(c.y2 - c.y1, c.x2 - c.x1) * 180) / Math.PI;
      if (angle > 90) angle -= 180;
      if (angle < -90) angle += 180;

      const txt = el("text", {
        x: c.mx.toFixed(1),
        y: c.my.toFixed(1),
        transform: `rotate(${angle.toFixed(1)} ${c.mx.toFixed(1)} ${c.my.toFixed(1)})`,
        "text-anchor": "middle",
        "dominant-baseline": "central",
        "font-family": "Inter, system-ui, sans-serif",
        "font-size": (fontSizePx * mpp).toFixed(2),
        "font-weight": c.tier === "major" ? 600 : 500,
        "letter-spacing": (0.04 * fontSizePx * mpp).toFixed(2),
        fill: isSat ? "rgba(255,255,255,0.92)" : c.tier === "major" ? "#374151" : "#5B6472",
        stroke: isSat ? "rgba(15,17,21,0.8)" : "rgba(255,255,255,0.92)",
        "stroke-width": (2.6 * mpp).toFixed(2),
        "stroke-linejoin": "round",
        "paint-order": "stroke",
        "pointer-events": "none",
      });
      txt.textContent = c.tier === "major" ? c.name.toUpperCase() : c.name;
      this.g.streetLabels.appendChild(txt);

      usedNames.add(c.name);
      placedBoxes.push({ sx, sy, halfW, halfH });
      placedLabels += 1;
    }
  }

  _renderWalkArea() {
    this.g.walkArea.innerHTML = "";
    this.g.maskCutout.setAttribute("d", "");
    this.g.maskLinesCutout.setAttribute("d", "");

    if (this.mode !== "site" && !this.drawMode) return;

    const source = this.drawMode && this.customResult ? this.customResult : this.gapDetail;
    if (!source) return;

    const key = String(this.walkMinutes);
    const beforeSegs = source.before_reach?.[key];
    const afterSegs = source.after_reach?.[key];
    const isSat = this.basemap === "sat" || this.basemap === "ortho";

    // Preferred: clean network-based street halos from before_reach / after_reach
    if (Array.isArray(beforeSegs) || Array.isArray(afterSegs)) {
      const beforeD = segsToPath(beforeSegs || []);
      const afterD = segsToPath(afterSegs || []);

      if (beforeD) {
        // Very light "today" reach wash so streets & buildings stay crisp and teal new reach is the focus
        this.g.walkArea.appendChild(
          el("path", {
            d: beforeD,
            fill: "none",
            stroke: isSat ? "rgba(255, 255, 255, 0.13)" : "rgba(15, 17, 21, 0.045)",
            "stroke-width": 44,
            "stroke-linecap": "round",
            "pointer-events": "none",
          })
        );
        this.g.walkArea.appendChild(
          el("path", {
            d: beforeD,
            fill: "none",
            stroke: isSat ? "rgba(255, 255, 255, 0.32)" : "rgba(15, 17, 21, 0.14)",
            "stroke-width": 1.1,
            "stroke-linecap": "round",
            "vector-effect": "non-scaling-stroke",
            "pointer-events": "none",
          })
        );
      }

      if (this.shedMode === "after" && afterD) {
        this.g.maskLinesCutout.setAttribute("d", beforeD || "");
        this.g.walkArea.appendChild(
          el("path", {
            d: afterD,
            fill: "none",
            stroke: isSat ? "rgba(20, 184, 166, 0.42)" : "rgba(15, 118, 110, 0.28)",
            "stroke-width": 52,
            "stroke-linecap": "round",
            mask: "url(#mask-new-walk-lines)",
            "pointer-events": "none",
          })
        );
        // Subtle crisp centreline along newly unlocked streets
        this.g.walkArea.appendChild(
          el("path", {
            d: afterD,
            fill: "none",
            stroke: isSat ? "rgba(45, 212, 191, 0.85)" : "rgba(15, 118, 110, 0.65)",
            "stroke-width": 2.2,
            "stroke-linecap": "round",
            "vector-effect": "non-scaling-stroke",
            mask: "url(#mask-new-walk-lines)",
            "pointer-events": "none",
          })
        );
      }
      return;
    }

    // Fallback: isochrone polygons if *_reach isn't available
    const beforeD = isochroneToPath(source.before_isochrone, this.walkMinutes);
    const afterD = isochroneToPath(source.after_isochrone, this.walkMinutes);

    if (beforeD) {
      this.g.walkArea.appendChild(
        el("path", {
          d: beforeD,
          fill: isSat ? "rgba(255, 255, 255, 0.08)" : "rgba(15, 17, 21, 0.035)",
          stroke: isSat ? "rgba(255, 255, 255, 0.45)" : "rgba(15, 17, 21, 0.2)",
          "stroke-width": 1,
          "stroke-dasharray": "3 3",
          "vector-effect": "non-scaling-stroke",
          "fill-rule": "evenodd",
        })
      );
    }

    if (this.shedMode === "after" && afterD) {
      this.g.maskCutout.setAttribute("d", beforeD || "");
      this.g.walkArea.appendChild(
        el("path", {
          d: afterD,
          fill: isSat ? "rgba(15, 118, 110, 0.34)" : "rgba(15, 118, 110, 0.22)",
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
          "stroke-width": 1.4,
          opacity: "0.8",
          "vector-effect": "non-scaling-stroke",
        })
      );
    }
  }

  _renderRoutes() {
    this.g.routes.innerHTML = "";
    if (this.mode !== "site" || !this.gapDetail) return;

    const mpp = this.cam.width / Math.max(1, this.viewport.w);

    const detourPts = getPolyline(this.gapDetail.detour_route);
    if (detourPts && detourPts.length >= 2) {
      const d = ptsToPath(detourPts);
      this.g.routes.appendChild(
        el("path", {
          d,
          fill: "none",
          stroke: "#FFFFFF",
          "stroke-width": 6.2,
          "stroke-linecap": "round",
          "stroke-linejoin": "round",
          opacity: "0.94",
          "vector-effect": "non-scaling-stroke",
        })
      );
      this.g.routes.appendChild(
        el("path", {
          d,
          fill: "none",
          stroke: "#E04420",
          "stroke-width": 3.4,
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
          "stroke-width": 7.5,
          "stroke-linecap": "round",
          opacity: "0.96",
          "vector-effect": "non-scaling-stroke",
        })
      );
      this.g.routes.appendChild(
        el("path", {
          d: sd,
          fill: "none",
          stroke: "#0F766E",
          "stroke-width": 3.8,
          "stroke-linecap": "round",
          "stroke-dasharray": "5 4",
          "vector-effect": "non-scaling-stroke",
        })
      );

      // Compute perpendicular offset + leader lines when A and B are close on screen (< 34px apart)
      const ax = scPts[0][0];
      const ay = -scPts[0][1];
      const bx = scPts[scPts.length - 1][0];
      const by = -scPts[scPts.length - 1][1];
      const dx = bx - ax;
      const dy = by - ay;
      const distM = Math.hypot(dx, dy);
      const distPx = distM / Math.max(0.01, mpp);

      // Unit direction from A to B
      const ux = distM > 0.1 ? dx / distM : 1;
      const uy = distM > 0.1 ? dy / distM : 0;
      const needOffset = distPx < 42;
      const offsetPx = needOffset ? 24 : 0;

      const labels = ["A", "B"];
      const anchors = [[ax, ay], [bx, by]];
      for (let i = 0; i < 2; i++) {
        const [px, py] = anchors[i];
        const sign = i === 0 ? -1 : 1;
        const lx = px + sign * ux * offsetPx * mpp + (needOffset ? -uy * 10 * mpp * sign : 0);
        const ly = py + sign * uy * offsetPx * mpp + (needOffset ? ux * 10 * mpp * sign : 0);

        if (needOffset) {
          // Exact anchor dot on the endpoint
          this.g.routes.appendChild(
            el("circle", {
              cx: px.toFixed(1),
              cy: py.toFixed(1),
              r: (3.6 * mpp).toFixed(2),
              fill: "#0F766E",
              stroke: "#FFFFFF",
              "stroke-width": (1.5 * mpp).toFixed(2),
            })
          );
          // Thin leader line to offset badge
          this.g.routes.appendChild(
            el("line", {
              x1: px.toFixed(1),
              y1: py.toFixed(1),
              x2: lx.toFixed(1),
              y2: ly.toFixed(1),
              stroke: "#0F766E",
              "stroke-width": 1.3,
              "vector-effect": "non-scaling-stroke",
            })
          );
        }

        const g = el("g", {
          class: "svg-endpoint",
          "data-x": lx.toFixed(1),
          "data-y": ly.toFixed(1),
        });
        g.appendChild(el("circle", { r: 8.5, fill: "#0F766E", stroke: "#FFFFFF", "stroke-width": 2 }));
        const t = el("text", {
          "text-anchor": "middle",
          "dominant-baseline": "central",
          fill: "#FFFFFF",
          "font-family": "JetBrains Mono, monospace",
          "font-size": 9.5,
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
        class: `svg-dest-pin is-${d.category}`,
        "data-x": d.x,
        "data-y": -d.y,
        tabindex: "0",
        role: "img",
        "aria-label": `${d.category.toUpperCase()}: ${d.name}`,
      });

      const opacity = d.newly_unlocked ? "1" : "0.72";
      if (d.category === "ttc") {
        // TTC: deep teal circle with crisp white inner dot
        g.appendChild(el("circle", { class: "dest-shape", r: 5.5, fill: "#0F766E", stroke: "#FFFFFF", "stroke-width": 1.6, opacity }));
        g.appendChild(el("circle", { r: 1.9, fill: "#FFFFFF", opacity }));
      } else if (d.category === "park") {
        // Park: green diamond
        g.appendChild(el("polygon", { class: "dest-shape", points: "0,-6.2 6.2,0 0,6.2 -6.2,0", fill: "#15803D", stroke: "#FFFFFF", "stroke-width": 1.4, opacity }));
      } else if (d.category === "school") {
        // School: dark ink triangle
        g.appendChild(el("polygon", { class: "dest-shape", points: "0,-6.2 6,4.8 -6,4.8", fill: "#0F1115", stroke: "#FFFFFF", "stroke-width": 1.4, opacity }));
      } else {
        // Library / other: slate square
        g.appendChild(el("rect", { class: "dest-shape", x: -4.8, y: -4.8, width: 9.6, height: 9.6, rx: 1.5, fill: "#525866", stroke: "#FFFFFF", "stroke-width": 1.4, opacity }));
      }

      const showTip = () => {
        const hasBefore = d.before_min !== null && d.before_min !== undefined && Number.isFinite(Number(d.before_min)) && Number(d.before_min) > 0;
        const beforeStr = hasBefore ? `${Number(d.before_min).toFixed(1)}` : "—";
        const sub = `${d.category.toUpperCase()} · ${beforeStr} → ${Number(d.after_min || 0).toFixed(1)} min`;
        this._showTooltip(d.x, -d.y, d.name, sub);
      };
      g.addEventListener("pointerenter", showTip);
      g.addEventListener("focus", showTip);
      g.addEventListener("pointerleave", () => this._hideTooltip());
      g.addEventListener("blur", () => this._hideTooltip());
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
      if (this.mode === "site" && isActive) continue;

      const pin = el("g", {
        class: `svg-gap-pin${isActive ? " is-selected" : ""}`,
        "data-x": x,
        "data-y": -y,
        "data-gap-id": gItem.id,
        tabindex: "0",
        role: "button",
        "aria-label": `Rank ${gItem.rank} ${gItem.title}`,
      });

      const isQuick = Boolean(gItem.is_quick_win);
      const fill = isActive ? "#E04420" : isQuick ? "#FFFFFF" : "#0F1115";
      const stroke = isActive ? "#FFFFFF" : isQuick ? "#E04420" : "#FFFFFF";
      const strokeWidth = isActive ? 2 : isQuick ? 2.1 : 1.3;
      const r = this.mode === "overview" ? (isActive ? 7.5 : isQuick ? 5.2 : 4.8) : 4.5;
      if (isActive) {
        pin.appendChild(el("circle", { r: 12, fill: "rgba(224, 68, 32, 0.22)" }));
      }
      pin.appendChild(
        el("circle", {
          class: "pin-dot",
          r,
          fill,
          stroke,
          "stroke-width": strokeWidth,
        })
      );

      const showTip = () => {
        const rk = String(gItem.rank || 0).padStart(2, "0");
        this._showTooltip(x, -y, `RANK ${rk} · ${gItem.title}`, `${Math.round(gItem.gap_m)} m gap → ${Math.round(gItem.detour_m)} m detour`);
      };
      pin.addEventListener("pointerenter", showTip);
      pin.addEventListener("focus", showTip);
      pin.addEventListener("pointerleave", () => this._hideTooltip());
      pin.addEventListener("blur", () => this._hideTooltip());
      pin.addEventListener("click", (e) => {
        if (this.drawMode) return;
        e.stopPropagation();
        this.cb.onGapPinClick?.(gItem.id);
      });
      pin.addEventListener("keydown", (e) => {
        if (this.drawMode) return;
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          this.cb.onGapPinClick?.(gItem.id);
        }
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
