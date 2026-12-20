// Single-store state, pure KPI parity math, list/drawer UI, search, and Draw-a-Connection controller.
import { api } from "./api.js";
import { Missing50mMap } from "./map.js";

/**
 * Pure single-source-of-truth KPI calculation for unlocked destinations.
 * Every badge, readout strip summary, map marker, and drawer list derives from this output.
 */
const KEEP_UPPER = new Set(["TTC", "GO", "YMCA", "II", "III", "IV", "NW", "NE", "SW", "SE", "CI", "SS", "PS", "CS", "CHS", "TDSB", "TCDSB", "ESL", "LRT"]);
const LOWER_WORDS = new Set(["OF", "AND", "THE", "AT", "IN", "ON", "FOR", "TO", "BY"]);

export function formatPlaceName(raw) {
  const s = String(raw || "").trim();
  if (!s) return "Destination";
  // Only transform strings that are effectively ALL-CAPS
  if (/[a-z]/.test(s) || !/[A-Z]{2,}/.test(s)) return s;
  const words = s.split(/(\s+|[-/&])/);
  return words
    .map((tok, i) => {
      if (!/[A-Z]/.test(tok)) return tok;
      if (KEEP_UPPER.has(tok)) return tok;
      if (i > 0 && LOWER_WORDS.has(tok)) return tok.toLowerCase();
      return tok.charAt(0) + tok.slice(1).toLowerCase();
    })
    .join("");
}

function fmtWalkPair(beforeMin, afterMin) {
  const hasBefore = beforeMin !== null && beforeMin !== undefined && Number.isFinite(Number(beforeMin)) && Number(beforeMin) > 0;
  const afterStr = `${Number(afterMin || 0).toFixed(1)} min`;
  return {
    hasBefore,
    beforeText: hasBefore ? `${Number(beforeMin).toFixed(1)}` : "—",
    afterText: afterStr,
  };
}

export function computeUnlockedDestinations(rawList = []) {
  const norm = (cat, id = "") => {
    const c = String(cat || "").toLowerCase();
    const idLow = String(id || "").toLowerCase();
    if (c.startsWith("ttc") || idLow.startsWith("ttc")) return "ttc";
    if (
      c.startsWith("school") ||
      idLow.startsWith("school") ||
      c.includes("public") ||
      c.includes("separate") ||
      c.includes("catholic") ||
      c.includes("private") ||
      c.includes("french")
    ) {
      return "school";
    }
    if (c.startsWith("lib") || idLow.startsWith("lib")) return "library";
    if (c.startsWith("park") || idLow.startsWith("park")) return "park";
    return "other";
  };

  const items = [];
  const counts = { ttc: 0, school: 0, library: 0, park: 0, other: 0, total: 0 };

  for (const d of rawList || []) {
    const category = norm(d.type || d.category, d.id);
    const rawBefore = d.before_min ?? (d.before_m != null ? d.before_m / 75 : null);
    const beforeMin = rawBefore !== null && Number.isFinite(Number(rawBefore)) && Number(rawBefore) > 0 ? Number(rawBefore) : null;
    const afterMin = Number(d.after_min ?? (d.after_m != null ? d.after_m / 75 : 0));
    const savedMin = d.saved_min != null && Number.isFinite(Number(d.saved_min))
      ? Number(d.saved_min)
      : beforeMin !== null
        ? Math.max(0, beforeMin - afterMin)
        : 0;
    const newlyUnlocked = d.newly_unlocked !== undefined
      ? Boolean(d.newly_unlocked)
      : (beforeMin === null || beforeMin > 10) && afterMin <= 10;

    items.push({
      id: d.id || `${category}-${d.name}`,
      category,
      name: formatPlaceName(d.name || "Destination"),
      x: d.x,
      y: d.y,
      lat: d.lat,
      lon: d.lon,
      highFreq: Boolean(d.high_freq),
      before_min: beforeMin,
      after_min: afterMin,
      saved_min: savedMin,
      newly_unlocked: newlyUnlocked,
    });

    if (newlyUnlocked) {
      counts.total += 1;
      if (category in counts) counts[category] += 1;
      else counts.other += 1;
    }
  }

  items.sort((a, b) => {
    if (a.newly_unlocked !== b.newly_unlocked) return a.newly_unlocked ? -1 : 1;
    return b.saved_min - a.saved_min;
  });

  const parts = [];
  if (counts.ttc) parts.push(`+${counts.ttc} TTC`);
  if (counts.school) parts.push(`+${counts.school} school${counts.school === 1 ? "" : "s"}`);
  if (counts.library) parts.push(`+${counts.library} librar${counts.library === 1 ? "y" : "ies"}`);
  if (counts.park) parts.push(`+${counts.park} park${counts.park === 1 ? "" : "s"}`);
  if (counts.other) parts.push(`+${counts.other} other`);

  return {
    items,
    newlyUnlocked: items.filter((x) => x.newly_unlocked),
    faster: items.filter((x) => !x.newly_unlocked && x.saved_min >= 0.4),
    counts,
    summaryLabel: `${counts.total} ${counts.total === 1 ? "place unlocks" : "places unlock"}`,
    breakdownLabel: parts.length ? parts.join(" · ") : "View walking times",
  };
}

function fmtNum(n) {
  if (n === null || n === undefined || Number.isNaN(Number(n))) return "–";
  return Math.round(Number(n)).toLocaleString("en-CA");
}

function fmtRank(r) {
  return String(Number(r) || 0).padStart(2, "0");
}

function fmtBarrier(t) {
  const map = {
    rail_corridor: "Rail corridor",
    water_ravine: "Water / ravine",
    park_school: "Park / school",
    fence_lot: "Fence / lot",
    sidewalk_arterial: "Arterial crossing",
  };
  return map[t] || t || "Barrier";
}

function cleanTitle(title) {
  return String(title || "").replace(/^#\d+\s*/, "");
}

const state = {
  overview: null,
  gaps: [],
  filteredGaps: [],
  activeGapId: null,
  activeDetail: null,
  mode: "site",
  basemap: "map",
  shedMode: "after",
  walkMinutes: 10,
  filter: "all",
  sort: "rank",
  searchText: "",
  drawerOpen: false,
  drawMode: false,
  pendingPointA: null,
  customLinks: [],
  customResult: null,
  layersVisible: {
    walkArea: true,
    buildings: true,
    rail: true,
    parksWater: true,
    destinations: true,
    otherGaps: true,
  },
};

// DOM references
const el = {
  svg: document.getElementById("map-svg"),
  stage: document.getElementById("map-stage"),
  toast: document.getElementById("status-toast"),
  gapList: document.getElementById("gap-list"),
  railSummary: document.getElementById("rail-summary"),
  railHandle: document.getElementById("rail-handle"),
  railHandleCount: document.getElementById("rail-handle-count"),
  leftRail: document.getElementById("left-rail"),
  searchInput: document.getElementById("search-input"),
  searchClear: document.getElementById("search-clear"),
  searchResults: document.getElementById("search-results"),
  sortSelect: document.getElementById("sort-select"),
  btnLayers: document.getElementById("btn-layers"),
  layersPopover: document.getElementById("layers-popover"),
  btnDraw: document.getElementById("btn-draw"),
  drawBanner: document.getElementById("draw-banner"),
  drawHint: document.getElementById("draw-hint"),
  btnDrawUndo: document.getElementById("btn-draw-undo"),
  btnDrawClear: document.getElementById("btn-draw-clear"),
  btnDrawExit: document.getElementById("btn-draw-exit"),
  drawer: document.getElementById("detail-drawer"),
  btnOpenDrawer: document.getElementById("btn-open-drawer"),
  btnCloseDrawer: document.getElementById("btn-close-drawer"),
  drawerEyebrow: document.getElementById("drawer-eyebrow"),
  drawerTitle: document.getElementById("drawer-title"),
  drawerSub: document.getElementById("drawer-sub"),
  drawerBody: document.getElementById("drawer-body"),
  ds1Label: document.getElementById("ds1-label"),
  ds1Val: document.getElementById("ds1-val"),
  ds2Label: document.getElementById("ds2-label"),
  ds2Val: document.getElementById("ds2-val"),
  ds3Label: document.getElementById("ds3-label"),
  ds3Val: document.getElementById("ds3-val"),
  readoutEyebrow: document.getElementById("readout-eyebrow"),
  readoutTitle: document.getElementById("readout-title"),
  m1Label: document.getElementById("m1-label"),
  m1Val: document.getElementById("m1-val"),
  m2Label: document.getElementById("m2-label"),
  m2Val: document.getElementById("m2-val"),
  m3Label: document.getElementById("m3-label"),
  m3Val: document.getElementById("m3-val"),
  m4Label: document.getElementById("m4-label"),
  m4Val: document.getElementById("m4-val"),
  m5Label: document.getElementById("m5-label"),
  m5Val: document.getElementById("m5-val"),
  unlockedMain: document.getElementById("unlocked-main"),
  unlockedSub: document.getElementById("unlocked-sub"),
  footerStats: document.getElementById("footer-stats"),
  footerRes: document.getElementById("footer-res"),
};

let toastTimer = null;
function showToast(msg, durationMs = 2600) {
  el.toast.textContent = msg;
  el.toast.hidden = false;
  if (toastTimer) clearTimeout(toastTimer);
  if (durationMs > 0) {
    toastTimer = setTimeout(() => {
      el.toast.hidden = true;
    }, durationMs);
  }
}

const map = new Missing50mMap(el.svg, el.stage, {
  onGapPinClick: (gapId) => {
    setMode("site");
    selectGap(gapId);
  },
  onDrawClick: (pt) => handleDrawClick(pt),
});

function updateFilterCounts() {
  const gs = state.gaps;
  const set = (id, v) => {
    const n = document.getElementById(id);
    if (n) n.textContent = String(v);
  };
  set("count-all", gs.length);
  set("count-quick", gs.filter((g) => g.is_quick_win).length);
  set("count-rail", gs.filter((g) => g.barrier_type === "rail_corridor").length);
  set("count-parks", gs.filter((g) => g.barrier_type === "park_school").length);
  set("count-fences", gs.filter((g) => g.barrier_type === "fence_lot").length);
}

function applyFilters() {
  const q = state.searchText.trim().toLowerCase();
  let list = state.gaps.filter((g) => {
    if (state.filter === "quick" && !g.is_quick_win) return false;
    if (state.filter === "rail" && g.barrier_type !== "rail_corridor") return false;
    if (state.filter === "parks" && g.barrier_type !== "park_school") return false;
    if (state.filter === "fences" && g.barrier_type !== "fence_lot") return false;
    if (q) {
      const hay = `${g.rank} ${g.title} ${g.neighbourhood} ${fmtBarrier(g.barrier_type)}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  if (state.sort === "ratio") list.sort((a, b) => (b.detour_ratio || 0) - (a.detour_ratio || 0));
  else if (state.sort === "saved") list.sort((a, b) => (b.walk_min_saved || 0) - (a.walk_min_saved || 0));
  else if (state.sort === "gap") list.sort((a, b) => (a.gap_m || 0) - (b.gap_m || 0));
  else if (state.sort === "residents") list.sort((a, b) => (b.res_within_10 || 0) - (a.res_within_10 || 0));
  else list.sort((a, b) => (a.rank || 0) - (b.rank || 0));

  state.filteredGaps = list;
  renderGapList();
}

function renderGapList() {
  el.gapList.innerHTML = "";
  el.railSummary.textContent = `${state.filteredGaps.length} of ${state.gaps.length} gaps`;
  el.railHandleCount.textContent = String(state.filteredGaps.length);

  if (state.filteredGaps.length === 0) {
    const empty = document.createElement("li");
    empty.className = "gap-empty";
    empty.textContent = "No matching gaps in the ranked list.";
    el.gapList.appendChild(empty);
    return;
  }

  for (const g of state.filteredGaps) {
    const li = document.createElement("li");
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `gap-row${g.id === state.activeGapId ? " is-active" : ""}`;
    btn.setAttribute("role", "option");
    btn.setAttribute("aria-selected", g.id === state.activeGapId ? "true" : "false");
    btn.dataset.gapId = g.id;

    const rankEl = document.createElement("span");
    rankEl.className = "gap-rank";
    rankEl.textContent = fmtRank(g.rank);

    const body = document.createElement("div");
    body.className = "gap-row-body";

    const title = document.createElement("div");
    title.className = "gap-row-title";
    title.textContent = cleanTitle(g.title);

    const sub = document.createElement("div");
    sub.className = "gap-row-sub";
    sub.textContent = `${g.neighbourhood || "Toronto"} · ${fmtBarrier(g.barrier_type)}`;

    const metric = document.createElement("div");
    metric.className = "gap-row-metric";
    const mText = document.createElement("span");
    mText.textContent = `${Math.round(g.gap_m)} m → ${Math.round(g.detour_m)} m`;
    const ratio = document.createElement("span");
    ratio.className = "muted";
    ratio.textContent = `${Number(g.detour_ratio || 0).toFixed(1)}×`;
    metric.append(mText, ratio);
    if (g.is_quick_win) {
      const tag = document.createElement("span");
      tag.className = "quick-tag";
      tag.textContent = "Quick win";
      metric.appendChild(tag);
    }

    body.append(title, sub, metric);
    btn.append(rankEl, body);
    btn.addEventListener("click", () => {
      setMode("site");
      selectGap(g.id);
      if (window.innerWidth <= 768) el.leftRail.classList.remove("is-open");
    });

    li.appendChild(btn);
    el.gapList.appendChild(li);
  }
}

function setMode(mode) {
  state.mode = mode;
  document.getElementById("mode-site").classList.toggle("is-active", mode === "site");
  document.getElementById("mode-overview").classList.toggle("is-active", mode === "overview");
  map.setMode(mode);
  if (mode === "overview") {
    map.fitOverview();
    renderOverviewReadout();
  } else if (state.activeDetail) {
    map.fitActiveSite();
    renderGapReadout();
  }
}

function setBasemap(bm) {
  state.basemap = bm;
  document.getElementById("basemap-map").classList.toggle("is-active", bm === "map");
  document.getElementById("basemap-sat").classList.toggle("is-active", bm === "sat" || bm === "ortho");
  const radios = document.querySelectorAll('input[name="basemap-radio"]');
  for (const r of radios) r.checked = r.value === bm;
  map.setBasemap(bm);
}

function setShed(shedMode, walkMinutes) {
  state.shedMode = shedMode;
  state.walkMinutes = walkMinutes;
  document.getElementById("shed-before").classList.toggle("is-active-accent", shedMode === "before");
  document.getElementById("shed-after").classList.toggle("is-active-teal", shedMode === "after");
  document.querySelectorAll("[data-minutes]").forEach((b) => {
    b.classList.toggle("is-active", Number(b.dataset.minutes) === walkMinutes);
  });
  map.setShedOptions(shedMode, walkMinutes);
}

function renderOverviewReadout() {
  const s = state.overview?.summary || {};
  el.readoutEyebrow.textContent = "ALL TORONTO · CITYWIDE OVERVIEW";
  el.readoutTitle.textContent = `${fmtNum(s.total_gaps || state.gaps.length)} verified pedestrian gaps`;
  el.m1Label.textContent = "Quick wins";
  el.m1Val.textContent = fmtNum(s.quick_wins);
  el.m2Label.textContent = "Median ratio";
  el.m2Val.textContent = s.median_detour_ratio ? `${Number(s.median_detour_ratio).toFixed(1)}×` : "–";
  el.m3Label.textContent = "Neighbourhoods";
  el.m3Val.textContent = fmtNum(s.neighbourhoods_covered || 158);
  el.m4Label.textContent = "Res-min / day";
  el.m4Val.textContent = fmtNum(s.total_daily_res_min);
  el.m5Label.textContent = "Residents 10m";
  el.m5Val.textContent = fmtNum(s.total_res_within_10);
  el.unlockedMain.textContent = "Inspect Rank 01";
  el.unlockedSub.textContent = "Click any pin or row";
}

function renderGapReadout() {
  const d = state.activeDetail;
  if (!d) return;
  const g = d.gap || {};
  const kpi = computeUnlockedDestinations(d.unlocked_destinations || []);
  const rk = fmtRank(g.rank);

  el.readoutEyebrow.textContent = `RANK ${rk} · ${g.neighbourhood || "Toronto"} · ${fmtBarrier(g.barrier_type).toUpperCase()}`;
  el.readoutTitle.textContent = cleanTitle(g.title);

  el.m1Label.textContent = "Gap";
  el.m1Val.textContent = `${Math.round(g.gap_m || d.shortcut_line?.length_m || 0)} m`;
  el.m2Label.textContent = "Detour";
  el.m2Val.textContent = `${Math.round(g.detour_m || d.detour_route?.length_m || 0)} m`;
  el.m3Label.textContent = "Ratio";
  el.m3Val.textContent = `${Number(g.detour_ratio || 0).toFixed(1)}×`;
  el.m4Label.textContent = "Saved";
  const saved = Number(g.walk_min_saved ?? Math.max(0, (g.detour_m - g.gap_m) / 75));
  el.m4Val.textContent = `${saved.toFixed(1)} min`;
  el.m5Label.textContent = "Residents 10m";
  el.m5Val.textContent = fmtNum(g.res_within_10);

  el.unlockedMain.textContent = kpi.summaryLabel;
  el.unlockedSub.textContent = kpi.breakdownLabel;

  if (state.drawerOpen && !state.drawMode) {
    renderDestinationsDrawer(d, kpi);
  }
}

function renderCustomReadout() {
  const res = state.customResult;
  if (!res) {
    el.readoutEyebrow.textContent = "DRAW A CONNECTION";
    el.readoutTitle.textContent = state.pendingPointA ? "Click point B to finish link" : "Click any two points on the map";
    el.m1Label.textContent = "Links";
    el.m1Val.textContent = String(state.customLinks.length);
    el.m2Label.textContent = "Length";
    el.m2Val.textContent = "–";
    el.m3Label.textContent = "Ratio";
    el.m3Val.textContent = "–";
    el.m4Label.textContent = "Solver";
    el.m4Val.textContent = "–";
    el.m5Label.textContent = "Residents 10m";
    el.m5Val.textContent = "–";
    el.unlockedMain.textContent = "0 places unlock";
    el.unlockedSub.textContent = "Draw to simulate";
    return;
  }

  const s = res.summary || {};
  const kpi = computeUnlockedDestinations(res.unlocked_destinations || []);
  el.readoutEyebrow.textContent = `CUSTOM SIMULATION · ${res.elapsed_ms != null ? `${Number(res.elapsed_ms).toFixed(1)} ms` : "LIVE"}`;
  el.readoutTitle.textContent = `${s.total_links || state.customLinks.length} custom connection${(s.total_links || 0) === 1 ? "" : "s"} (${s.feasible_links || 0} clear)`;

  el.m1Label.textContent = "Total length";
  el.m1Val.textContent = `${Math.round(s.total_length_m || 0)} m`;
  el.m2Label.textContent = "New area";
  el.m2Val.textContent = `${((s.area_gain_m2 || 0) / 10000).toFixed(1)} ha`;
  el.m3Label.textContent = "Avg ratio";
  el.m3Val.textContent = s.avg_detour_ratio ? `${Number(s.avg_detour_ratio).toFixed(1)}×` : "–";
  el.m4Label.textContent = "Res-min/day";
  el.m4Val.textContent = fmtNum(s.daily_res_min_saved);
  el.m5Label.textContent = "Residents 10m";
  el.m5Val.textContent = fmtNum(s.residents_within_10);

  el.unlockedMain.textContent = kpi.summaryLabel;
  el.unlockedSub.textContent = kpi.breakdownLabel;

  renderDrawDrawer(res, kpi);
}

function renderDestinationsDrawer(detail, kpi) {
  const g = detail.gap || {};
  el.drawerEyebrow.textContent = `RANK ${fmtRank(g.rank)} · UNLOCKED ACCESS`;
  el.drawerTitle.textContent = cleanTitle(g.title);
  el.drawerSub.textContent = `${g.neighbourhood || "Toronto"} · 10-minute walk comparison`;

  el.ds1Label.textContent = "Newly reached";
  el.ds1Val.textContent = String(kpi.counts.total);
  el.ds2Label.textContent = "Residents 10m";
  el.ds2Val.textContent = fmtNum(g.res_within_10);
  el.ds3Label.textContent = "Res-min / day";
  el.ds3Val.textContent = fmtNum(g.daily_res_min);

  el.drawerBody.innerHTML = "";
  const appendSection = (title, items) => {
    if (!items.length) return;
    const h = document.createElement("div");
    h.className = "drawer-section-title";
    h.textContent = `${title} (${items.length})`;
    el.drawerBody.appendChild(h);

    for (const d of items) {
      const row = document.createElement("div");
      row.className = "dest-row";

      const main = document.createElement("div");
      main.className = "dest-main";
      const nm = document.createElement("div");
      nm.className = "dest-name";
      nm.textContent = d.name;
      const mt = document.createElement("div");
      mt.className = "dest-meta";
      mt.textContent = `${d.category.toUpperCase()}${d.highFreq ? " · High frequency" : ""}`;
      main.append(nm, mt);

      const tm = document.createElement("div");
      tm.className = "dest-time";
      const pair = fmtWalkPair(d.before_min, d.after_min);
      const b = document.createElement("span");
      b.className = pair.hasBefore ? "dest-time-before" : "";
      if (!pair.hasBefore) b.style.color = "var(--ink-muted)";
      b.textContent = pair.beforeText;
      const arrow = document.createTextNode(" → ");
      const a = document.createElement("span");
      a.className = "dest-time-after";
      a.textContent = pair.afterText;
      const sv = document.createElement("div");
      sv.className = "dest-save";
      sv.textContent = pair.hasBefore ? `saves ${d.saved_min.toFixed(1)} min` : "newly reachable";
      tm.append(b, arrow, a, sv);

      row.append(main, tm);
      el.drawerBody.appendChild(row);
    }
  };

  if (!kpi.items.length) {
    const empty = document.createElement("p");
    empty.style.cssText = "color:var(--ink-secondary);font-size:12px;margin:12px 0;";
    empty.textContent = "No destination records returned for this site.";
    el.drawerBody.appendChild(empty);
    return;
  }

  appendSection("Newly within 10 minutes", kpi.newlyUnlocked);
  appendSection("Faster existing access", kpi.faster);
}

function renderDrawDrawer(res, kpi) {
  const s = res.summary || {};
  el.drawerEyebrow.textContent = `DRAW A CONNECTION · ${Number(res.elapsed_ms || 0).toFixed(1)} MS`;
  el.drawerTitle.textContent = "Feasibility & Impact";
  el.drawerSub.textContent = `${s.feasible_links || 0} of ${s.total_links || 0} links clear physical barrier checks`;

  el.ds1Label.textContent = "Newly reached";
  el.ds1Val.textContent = String(kpi.counts.total);
  el.ds2Label.textContent = "Area gain";
  el.ds2Val.textContent = `${((s.area_gain_m2 || 0) / 10000).toFixed(1)} ha`;
  el.ds3Label.textContent = "Res-min / day";
  el.ds3Val.textContent = fmtNum(s.daily_res_min_saved);

  el.drawerBody.innerHTML = "";
  const h = document.createElement("div");
  h.className = "drawer-section-title";
  h.textContent = `Simulated links (${(res.links || []).length})`;
  el.drawerBody.appendChild(h);

  for (const lk of res.links || []) {
    const card = document.createElement("div");
    card.className = "link-card";

    const head = document.createElement("div");
    head.className = "link-card-head";
    const lbl = document.createElement("span");
    lbl.textContent = `Link ${String((lk.index ?? 0) + 1).padStart(2, "0")} · ${Math.round(lk.length_m || 0)} m`;
    const badge = document.createElement("span");
    const st = lk.status || (lk.feasible ? "clear" : "blocked");
    badge.className = `status-tag is-${st}`;
    badge.textContent = st;
    head.append(lbl, badge);
    card.appendChild(head);

    if (lk.detour_m != null) {
      const m = document.createElement("div");
      m.className = "link-card-metrics";
      m.textContent = `Detour ${Math.round(lk.detour_m)} m (${Number(lk.detour_ratio || 0).toFixed(1)}×)`;
      card.appendChild(m);
    }

    const checks = lk.checks || {};
    const cRow = document.createElement("div");
    cRow.className = "link-checks";
    for (const [k, raw] of Object.entries(checks)) {
      const isObj = typeof raw === "object" && raw !== null;
      const isHit = isObj ? Boolean(raw.hit) : Boolean(raw);
      const count = isObj && Number.isFinite(raw.count) ? raw.count : 0;
      const ch = document.createElement("span");
      ch.className = `check-chip${isHit ? " is-hit" : ""}`;
      ch.textContent = isHit && count > 0 ? `${k}: hit (${count})` : `${k}: ${isHit ? "hit" : "ok"}`;
      cRow.appendChild(ch);
    }
    card.appendChild(cRow);

    const notes = [...(lk.blockers || []), ...(lk.warnings || [])];
    if (notes.length) {
      const n = document.createElement("div");
      n.className = "link-card-note";
      n.textContent = notes.join(" · ");
      card.appendChild(n);
    }

    el.drawerBody.appendChild(card);
  }

  if (kpi.newlyUnlocked.length) {
    const uHead = document.createElement("div");
    uHead.className = "drawer-section-title";
    uHead.textContent = `Newly unlocked (${kpi.newlyUnlocked.length})`;
    el.drawerBody.appendChild(uHead);
    for (const d of kpi.newlyUnlocked.slice(0, 20)) {
      const row = document.createElement("div");
      row.className = "dest-row";
      row.innerHTML = "";
      const main = document.createElement("div");
      main.className = "dest-main";
      const nm = document.createElement("div");
      nm.className = "dest-name";
      nm.textContent = d.name;
      const mt = document.createElement("div");
      mt.className = "dest-meta";
      mt.textContent = d.category.toUpperCase();
      main.append(nm, mt);
      const tm = document.createElement("div");
      tm.className = "dest-time";
      const pair = fmtWalkPair(d.before_min, d.after_min);
      tm.textContent = `${pair.beforeText} → ${pair.afterText}`;
      row.append(main, tm);
      el.drawerBody.appendChild(row);
    }
  }
}

function setDrawerOpen(open) {
  state.drawerOpen = open;
  el.drawer.hidden = !open;
  el.btnOpenDrawer.setAttribute("aria-expanded", open ? "true" : "false");
  if (open) {
    if (state.drawMode && state.customResult) {
      renderDrawDrawer(state.customResult, computeUnlockedDestinations(state.customResult.unlocked_destinations || []));
    } else if (state.activeDetail) {
      renderDestinationsDrawer(state.activeDetail, computeUnlockedDestinations(state.activeDetail.unlocked_destinations || []));
    }
  }
}

function setDrawMode(enabled) {
  state.drawMode = enabled;
  state.pendingPointA = null;
  el.btnDraw.classList.toggle("is-active", enabled);
  el.drawBanner.hidden = !enabled;

  if (enabled) {
    el.drawHint.textContent = "Click point A on the map, then point B to test a shortcut.";
    setDrawerOpen(true);
    renderCustomReadout();
    map.setDrawState({
      drawMode: true,
      pendingPointA: null,
      customLinks: state.customLinks,
      customResult: state.customResult,
      unlockedList: state.customResult ? computeUnlockedDestinations(state.customResult.unlocked_destinations).items : [],
    });
  } else {
    map.setDrawState({
      drawMode: false,
      pendingPointA: null,
      customLinks: state.customLinks,
      customResult: null,
      unlockedList: state.activeDetail ? computeUnlockedDestinations(state.activeDetail.unlocked_destinations).items : [],
    });
    if (state.mode === "overview") renderOverviewReadout();
    else renderGapReadout();
  }
}

async function handleDrawClick(pt) {
  if (!state.pendingPointA) {
    state.pendingPointA = pt;
    el.drawHint.textContent = "Now click point B to evaluate this shortcut.";
    map.setDrawState({
      drawMode: true,
      pendingPointA: pt,
      customLinks: state.customLinks,
      customResult: state.customResult,
    });
    return;
  }

  const link = {
    a: { lat: state.pendingPointA.lat, lon: state.pendingPointA.lon },
    b: { lat: pt.lat, lon: pt.lon },
  };
  state.pendingPointA = null;
  if (state.customLinks.length >= 25) {
    showToast("Maximum 25 links per simulation.");
    return;
  }
  state.customLinks.push(link);
  el.drawHint.textContent = "Evaluating link…";
  await runEvaluateLinks();
}

async function runEvaluateLinks() {
  if (!state.customLinks.length) {
    state.customResult = null;
    renderCustomReadout();
    map.setDrawState({ drawMode: state.drawMode, pendingPointA: null, customLinks: [], customResult: null, unlockedList: [] });
    return;
  }
  const first = state.customLinks[0];
  const center = {
    lat: (first.a.lat + first.b.lat) / 2,
    lon: (first.a.lon + first.b.lon) / 2,
  };
  try {
    const res = await api.evaluateLinks(center, state.customLinks);
    state.customResult = res;
    el.drawHint.textContent = `Evaluated in ${Number(res.elapsed_ms || 0).toFixed(1)} ms. Click to add another link.`;
    const kpi = computeUnlockedDestinations(res.unlocked_destinations || []);
    map.setDrawState({
      drawMode: true,
      pendingPointA: null,
      customLinks: state.customLinks,
      customResult: res,
      unlockedList: kpi.items,
    });
    renderCustomReadout();
    setDrawerOpen(true);
  } catch (err) {
    console.error(err);
    showToast(`Evaluation error: ${err.message}`, 3500);
    el.drawHint.textContent = "Error evaluating link. Click to try again.";
  }
}

async function selectGap(gapId, { fly = true } = {}) {
  state.activeGapId = gapId;
  renderGapList();
  try {
    const detail = await api.gap(gapId);
    state.activeDetail = detail;
    const kpi = computeUnlockedDestinations(detail.unlocked_destinations || []);
    map.setGapDetail(detail, kpi.items);
    if (fly && state.mode === "site") map.fitActiveSite();
    renderGapReadout();
  } catch (err) {
    console.error(err);
    showToast(`Could not load ${gapId}: ${err.message}`, 3500);
  }
}

// Debounced live search via /api/search
let searchTimer = null;
function bindUI() {
  document.getElementById("mode-site").addEventListener("click", () => setMode("site"));
  document.getElementById("mode-overview").addEventListener("click", () => setMode("overview"));

  document.getElementById("basemap-map").addEventListener("click", () => setBasemap("map"));
  document.getElementById("basemap-sat").addEventListener("click", () => {
    setBasemap(state.basemap === "ortho" ? "ortho" : "sat");
  });

  document.querySelectorAll('input[name="basemap-radio"]').forEach((r) => {
    r.addEventListener("change", () => {
      if (r.checked) setBasemap(r.value);
    });
  });

  document.querySelectorAll("[data-shed]").forEach((b) => {
    b.addEventListener("click", () => setShed(b.dataset.shed, state.walkMinutes));
  });

  document.querySelectorAll("[data-minutes]").forEach((b) => {
    b.addEventListener("click", () => setShed(state.shedMode, Number(b.dataset.minutes)));
  });

  el.btnLayers.addEventListener("click", (e) => {
    e.stopPropagation();
    const open = el.layersPopover.hidden;
    el.layersPopover.hidden = !open;
    el.btnLayers.setAttribute("aria-expanded", open ? "true" : "false");
  });

  document.addEventListener("click", (e) => {
    if (!el.layersPopover.hidden && !el.layersPopover.contains(e.target) && e.target !== el.btnLayers) {
      el.layersPopover.hidden = true;
      el.btnLayers.setAttribute("aria-expanded", "false");
    }
  });

  document.querySelectorAll("[data-layer]").forEach((chk) => {
    chk.addEventListener("change", () => {
      state.layersVisible[chk.dataset.layer] = chk.checked;
      map.setLayerVisibility(state.layersVisible);
    });
  });

  document.querySelectorAll(".filter-tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      state.filter = tab.dataset.filter;
      document.querySelectorAll(".filter-tab").forEach((t) => {
        const active = t === tab;
        t.classList.toggle("is-active", active);
        t.setAttribute("aria-selected", active ? "true" : "false");
      });
      applyFilters();
    });
  });

  el.sortSelect.addEventListener("change", () => {
    state.sort = el.sortSelect.value;
    applyFilters();
  });

  el.searchInput.addEventListener("input", () => {
    const val = el.searchInput.value;
    state.searchText = val;
    el.searchClear.hidden = !val;
    applyFilters();

    if (searchTimer) clearTimeout(searchTimer);
    if (val.trim().length < 2) {
      el.searchResults.hidden = true;
      return;
    }
    searchTimer = setTimeout(async () => {
      try {
        const data = await api.search(val.trim(), 10);
        const results = data.results || [];
        el.searchResults.innerHTML = "";
        if (!results.length) {
          el.searchResults.hidden = true;
          return;
        }
        for (const r of results) {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "search-result-row";
          const main = document.createElement("div");
          main.className = "search-result-main";
          const t = document.createElement("div");
          t.className = "search-result-title";
          t.textContent = formatPlaceName(cleanTitle(r.title));
          const s = document.createElement("div");
          s.className = "search-result-sub";
          s.textContent = r.subtitle || "";
          main.append(t, s);
          const tp = document.createElement("span");
          tp.className = "search-result-type";
          tp.textContent = r.type;
          btn.append(main, tp);

          btn.addEventListener("click", async () => {
            el.searchResults.hidden = true;
            if (r.gap_id || r.type === "gap") {
              setMode("site");
              await selectGap(r.gap_id || r.id);
            } else if (typeof r.lat === "number" && typeof r.lon === "number") {
              setMode("site");
              const bundle = await api.area(r.lat, r.lon, 1500);
              map.setAreaBundle(bundle);
              map.flyTo(bundle.center.x, -bundle.center.y, 1600, 420);
            }
          });
          el.searchResults.appendChild(btn);
        }
        el.searchResults.hidden = false;
      } catch {
        el.searchResults.hidden = true;
      }
    }, 180);
  });

  el.searchClear.addEventListener("click", () => {
    el.searchInput.value = "";
    state.searchText = "";
    el.searchClear.hidden = true;
    el.searchResults.hidden = true;
    applyFilters();
  });

  el.btnDraw.addEventListener("click", () => setDrawMode(!state.drawMode));
  el.btnDrawExit.addEventListener("click", () => setDrawMode(false));
  el.btnDrawUndo.addEventListener("click", () => {
    if (state.pendingPointA) {
      state.pendingPointA = null;
      map.setDrawState({ drawMode: true, pendingPointA: null, customLinks: state.customLinks, customResult: state.customResult });
      return;
    }
    state.customLinks.pop();
    runEvaluateLinks();
  });
  el.btnDrawClear.addEventListener("click", () => {
    state.pendingPointA = null;
    state.customLinks = [];
    runEvaluateLinks();
  });

  el.btnOpenDrawer.addEventListener("click", () => {
    if (state.mode === "overview" && state.gaps[0] && !state.drawMode) {
      setMode("site");
      selectGap(state.activeGapId || state.gaps[0].id);
      return;
    }
    setDrawerOpen(!state.drawerOpen);
  });
  el.btnCloseDrawer.addEventListener("click", () => setDrawerOpen(false));

  document.getElementById("btn-zoom-in").addEventListener("click", () => map.zoomBy(0.65));
  document.getElementById("btn-zoom-out").addEventListener("click", () => map.zoomBy(1.5));
  document.getElementById("btn-zoom-fit").addEventListener("click", () => {
    if (state.mode === "overview") map.fitOverview();
    else map.fitActiveSite();
  });

  el.railHandle.addEventListener("click", () => {
    const open = el.leftRail.classList.toggle("is-open");
    el.railHandle.setAttribute("aria-expanded", open ? "true" : "false");
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (!el.layersPopover.hidden) {
        el.layersPopover.hidden = true;
      } else if (state.drawMode && state.pendingPointA) {
        state.pendingPointA = null;
        map.setDrawState({ drawMode: true, pendingPointA: null, customLinks: state.customLinks, customResult: state.customResult });
      } else if (state.drawerOpen) {
        setDrawerOpen(false);
      }
    }
  });
}

async function boot() {
  bindUI();
  setShed("after", 10);
  try {
    const overview = await api.overview();
    state.overview = overview;
    state.gaps = overview.gaps || [];
    map.setOverviewData(overview);

    const s = overview.summary || {};
    if (s.nodes && s.edges) {
      el.footerStats.textContent = `${fmtNum(s.nodes)} nodes · ${fmtNum(s.edges)} edges`;
    }
    if (s.total_res_within_10) {
      el.footerRes.textContent = `${fmtNum(s.total_res_within_10)} residents`;
    }

    updateFilterCounts();
    applyFilters();

    if (state.gaps.length > 0) {
      await selectGap(state.gaps[0].id);
    } else {
      renderOverviewReadout();
    }
  } catch (err) {
    console.error("Boot failed:", err);
    el.readoutTitle.textContent = "Backend unavailable";
    el.railSummary.textContent = "Error loading data";
    showToast(`Failed to load overview: ${err.message}`, 0);
  }
}

boot();
