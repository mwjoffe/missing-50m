# DEMO_SPEC.md — The Missing 50 Metres (Swiss Precision UI)

## 1. Aesthetic & Layout Philosophy

**Swiss Precision Light Architectural Chrome**: A flat, high-contrast cartographic workbench inspired by Swiss transit signage and architectural drawings. No decorative glassmorphism, no floating card stacks, no drop-shadow clutter, no pill badges, and no progress bars inside list rows.

- **Rendering Engine:** 100% pure inline `<svg>` inside a single viewport stage (`0` `<canvas>` elements). Vector layers, `<mask>` walk-area diffs, and slippy Web Mercator satellite `<image>` tiles all compose inside one `<svg>`.
- **Zero Build Step:** Vanilla ES modules (`type="module"`) loaded directly from `web/index.html`.
- **Relative URLs Only:** Every API request (`./api/...`) and font URL (`./fonts/...`) is strictly relative so the app operates behind any subpath or reverse proxy.

## 2. Design Tokens

| Token | Value | Usage |
|---|---|---|
| `--surface` | `#FFFFFF` | Top bar, left rail, readout strip, drawer, popovers |
| `--canvas` | `#F7F8FA` | SVG map stage background, recessed controls |
| `--canvas-hover` | `#F1F3F6` | Row hover, subtle interactive feedback |
| `--border` | `#E4E7EC` | 1 px architectural hairlines separating docked zones |
| `--border-strong` | `#CBD2D9` | Focused inputs, active control outlines |
| `--ink` | `#0F1115` | Primary typography, titles, active metrics |
| `--ink-secondary` | `#525866` | Neighbourhoods, metadata, labels, inactive tabs |
| `--ink-muted` | `#7A8291` | Hints, minor tick labels, placeholders |
| `--accent` | `#E04420` | Single chrome accent: active interactive states, primary CTA, existing walking detour |
| `--accent-soft` | `rgba(224, 68, 32, 0.08)` | Selected row wash, active detour emphasis |
| `--data-teal` | `#0F766E` | Reserved strictly for map data semantics: proposed shortcut line & newly reached walk area |
| `--data-teal-soft` | `rgba(15, 118, 110, 0.16)` | Newly unlocked walk-area mask fill |
| `--warn` | `#B45309` | Caution barrier status in Draw-a-Connection |
| `--radius-xs` | `2px` | Tags, micro-indicators, keycaps |
| `--radius-sm` | `3px` | Buttons, segmented controls, filter tabs |
| `--radius-md` | `4px` | Inputs, popovers, inline panels (maximum radius) |

### Hard Geometry Constraints
- Border radius never exceeds `4px`.
- Zero `9999px` pill badges.
- Zero progress bars inside ranked list rows.
- Zero floating multi-card stacks over the map.

## 3. Self-Hosted Typography (`web/fonts/`)

| Role | Family | Source File | Features |
|---|---|---|---|
| Display / Headers | `Plus Jakarta Sans` | `./fonts/plus-jakarta-sans-latin.woff2` | Weight 500–700, tight tracking `-0.02em` |
| UI / Body | `Inter` | `./fonts/inter-latin.woff2` | Weight 400–700 |
| Tabular Numerals & Codes | `JetBrains Mono` | `./fonts/jetbrains-mono-latin.woff2` | Weight 400–600, `font-variant-numeric: tabular-nums` |

## 4. Three-Zone Docked Layout

### A. Top Bar (`48px` height, full width)
- Brand wordmark (`The Missing 50m` + compact geometric mark)
- View mode segmented switch: `Site` | `All Toronto`
- `Layers` popover trigger:
  - Basemap radio selector: `Street map` / `Satellite` / `2025 Aerial 8 cm`
  - Vector overlay checkboxes: `Walk area`, `Buildings`, `Rail corridors`, `Parks & water`, `Destinations`, `Other gaps`
- Quick basemap toggle: `Map` | `Satellite`
- Walk-shed controls: `Today` | `With shortcut` + minute selector `5m` | `10m` | `15m`
- Primary action button: `Draw a connection` (toggles live interactive drawing mode)

### B. Left Rail (`336px` desktop, collapsible bottom sheet on mobile `<= 768px`)
- Search input (filters ranked gaps immediately + queries `GET /api/search` for neighbourhoods, TTC stops, schools, libraries)
- Compact filter tabs: `All N`, `Quick wins N`, `Rail`, `Parks`, `Fences`
- Sort dropdown: `Rank`, `Detour ratio`, `Time saved`, `Shortest gap`, `Residents`
- Single-focus ranked list rows:
  - Two-digit mono rank index (`01`..`96` — never `#01`)
  - Street connection title (`Emerson Ave to Primrose Ave` — never prefixed with `#`)
  - Official neighbourhood subtitle
  - Single concise metric summary (`25 m → 795 m · 31.8×`)

### C. Pure-SVG Map Stage + Bottom Readout Strip + Right Slide-Over Drawer (`360px`)
- **Pure-SVG Map Stage (`#map-svg`):**
  - Slippy Web Mercator imagery layer (`<g id="layer-tiles">`) under vector overlays. Requests `./api/tile/sat/{z}/{y}/{x}` at `z <= 14` even when `2025 Aerial 8 cm` is active; requests `./api/tile/ortho/{z}/{y}/{x}` at `z >= 15`.
  - Context vector layers: waterbodies, parks, buildings (muted in satellite mode), streets, pedestrian paths, expressways, rail tracks.
  - Two-part walk-area polygon rendered via SVG `<mask>` so newly unlocked area (`after - before`) stands out cleanly in deep teal (`#0F766E`) without muddy double-alpha overlap.
  - Active detour path (`#E04420`), proposed shortcut line (`#0F766E`, dashed/solid high-contrast stroke with halo), endpoints `A`/`B`, and newly unlocked destination markers.
  - All-Toronto overview pins (`01..96`) with hover/focus tooltip and click-to-fly-to (pointer capture deferred until drag delta > `4px`).
- **Bottom Readout Strip (docked inside map stage bottom edge, single horizontal row):**
  - Active site header: `RANK 01 · Emerson Ave to Primrose Ave` (no `#` prefix)
  - Core metrics (mono tabular): gap length, detour length, time saved, detour ratio, residents within 10 min
  - Interactive unlocked summary trigger: e.g., `12 places unlock (+7 TTC, +5 parks)` — opens the Right Slide-Over Drawer.
- **Right Slide-Over Drawer (`360px` desktop, overlay sheet on mobile):**
  - Shows exact before/after walking distance & time for every newly unlocked TTC stop, school, library, and park derived from `computeUnlockedDestinations()`.
  - In `Draw a connection` mode, shows per-link feasibility checks (building, rail, water, expressway, parcel), live solver latency (`elapsed_ms`), and aggregate 10-minute impact.

## 5. Engineering Invariants

1. **Single-Store KPI Parity:** `computeUnlockedDestinations(destinations)` in `web/app.js` is the single pure function feeding the readout strip, category badges, map pins, and slide-over drawer.
2. **Projection Parity:** Exact equirectangular tangent plane matching Python backend:
   - `LAT0 = 43.7000`, `LON0 = -79.4000`
   - `M_PER_DEG_LAT = 111132.0`
   - `M_PER_DEG_LON = 111320.0 * Math.cos(43.7000 * Math.PI / 180)`
   - `WALK_SPEED_MPS = 1.25`
3. **Pointer Capture Threshold:** Never call `setPointerCapture()` on `pointerdown`; capture only after movement exceeds `4px` so SVG pin clicks and draw clicks work cleanly.
4. **Mobile Resize Guard:** `ResizeObserver` ignores height-only jitter on mobile viewports so virtual keyboard / browser chrome collapse does not cancel camera fly-to animations.
