# The Missing 50 Metres (Toronto)

A pure-SVG interactive map and open-data analysis engine that identifies short missing pedestrian links across Toronto where a 10–85 m barrier forces long walking detours.

**Live demo (GitHub Pages):** https://mwjoffe.github.io/missing-50m/ *(all 96 pre-computed sites; live Draw-a-Connection simulation requires running the local Python server below)*

![Ranked street map view showing Rank 01 Perth Ave Connector](./docs/screenshots/desktop_initial.png)

## Architecture

- **No heavy GIS stack** (`shapely`, `geopandas`, `scipy`, `pyproj`) — pure Python 3 stdlib + `numpy` + `requests`.
- **No frontend build step** — vanilla ES modules + pure inline `<svg>` (`0` `<canvas>` elements) + self-hosted OFL fonts.
- **Data Pipeline (`pipeline/`)** — ingests 15 City of Toronto Open Data CKAN datasets, builds a `64,708`-node / `87,096`-edge walkable NumPy graph with two-tier population allocation, applies 9 physical/false-positive barrier guards, and dual-verifies candidates against OpenStreetMap API 0.6.
- **Live Server (`server/`)** — dual-stack `ThreadingHTTPServer` serving the UI, REST API, `< 2 ms` warm `POST /api/evaluate-links` Draw-a-Connection solver, and a bounded, disk-cached GTA satellite / 2025 8 cm aerial tile proxy.
- **Frontend (`web/`)** — Swiss Precision light architectural layout with SVG `<mask>` walk-area diffs, slippy satellite/aerial imagery, search/filters, and right slide-over drawer.

## Quick Start

The processed graph, `ranked_gaps.json`, and `city_overview.json` are included so you can run the server immediately:

```bash
python3 -m venv .venv
.venv/bin/pip install numpy requests
.venv/bin/python server/app.py --host :: --port 8979
```

Open `http://127.0.0.1:8979`.

To run the automated API and latency tests:

```bash
.venv/bin/python server/test_server.py
```

### Rebuild Data From Scratch (Optional)

Raw downloads and 500 m parcel/building tiles are excluded via `.gitignore`. To regenerate everything from City of Toronto Open Data and OpenStreetMap:

```bash
.venv/bin/python pipeline/fetch_data.py
.venv/bin/python pipeline/build_graph.py
.venv/bin/python pipeline/discover_gaps.py
```

## Key Numbers (This Build)

- **Walkable graph:** `64,708` nodes, `87,096` edges (`2,761,720` residents allocated)
- **OSM-verified gaps:** `96` (`19` quick wins under 50 m) across `61/158` neighbourhoods
- **Median detour ratio:** `11.9×`
- **Residents within 10 min:** `403,745` deduplicated (`30,314` daily resident-minutes saved)
- **Live solver latency:** `1.63–1.85 ms` warm server time on `POST /api/evaluate-links`

## Screenshots

| All Toronto Overview | Satellite Overlay |
|---|---|
| ![All Toronto overview](./docs/screenshots/desktop_city_overview.png) | ![Satellite overlay](./docs/screenshots/desktop_satellite.png) |

| Unlocked Destinations Drawer | Draw a Connection |
|---|---|
| ![Unlocked drawer](./docs/screenshots/desktop_drawer.png) | ![Draw mode](./docs/screenshots/desktop_draw_mode.png) |

## Docs

- [DEMO_SPEC.md](./DEMO_SPEC.md) — UI specification and Swiss Precision design tokens
- [DATA_MANIFEST.json](./DATA_MANIFEST.json) — Projection constants, CKAN refresh metadata, and dataset counts
