# lghap-cog

Convert the **LGHAP v2 global daily 1-km gap-free AOD** dataset from its
distributed NetCDF form into internally-tiled, LZW-compressed GeoTIFFs that
support fast spatial-subset access, covering the full published archive
(2000–2024).

The source data ships as monthly ZIPs of daily NetCDF files (one global grid
per day, stored as zlib-compressed `uint16` AOD at 550 nm). This tool streams
each month — download → unzip → reproject/encode → write GeoTIFF → clean up —
so the working-disk footprint stays small even though the full archive is large.

---

## The dataset

| | |
|---|---|
| Product | LGHAP v2: Global daily 1-km gap-free AOD grids (AOD at 550 nm) |
| Authors | Bai, K.; Li, K. *et al.* (East China Normal University) |
| Coverage | **2000-01-01 – 2024-12-31** (2025 not yet released — see [Coverage](#coverage)) |
| Grid | 36000 × 12000, 0.01° (~1 km at equator), EPSG:4326 |
| Extent | lon −180°…180°, lat −58°…62° (global land latitudes) |
| Per-day NetCDF | ~165 MB (zlib `uint16`) |
| License | CC-BY-4.0 |

Distribution: Zenodo community [`ecnu_lghap`](https://zenodo.org/communities/ecnu_lghap),
one record per year. Record IDs are mapped in [`lghap_cog/config.py`](lghap_cog/config.py).

## Output format

```
cogs/
└── AOD550/
    └── <year>/
        └── AOD550_YYYY-MM-DD.tif
```

Each GeoTIFF is:

- **CRS** EPSG:4326, north-up, 36000 × 12000 px, 0.01° resolution
- **Internally tiled** 512 × 512, **LZW** compression (`PREDICTOR=2` for integer
  output, `PREDICTOR=3` for float) — only the tiles overlapping your query are
  decoded
- **Default `uint8`** band storing `AOD × 50` (`scale_factor = 0.02`,
  `add_offset = 0`), nodata = `255`. Decoded AOD = `raw × 0.02`, valid range
  0–5.08, quantization error ≤ 0.02. `scale_factor`/`add_offset` are written as
  GDAL band metadata, so `rasterio`/`gdal` unscale automatically.
- **No internal overviews** (omitted by design to save ~30 % storage — see
  [`docs/DESIGN.md`](docs/DESIGN.md))

Other encodings are available via `--dtype` (`uint16`, `float32`, `float64`).

A run optionally appends a `manifest.csv` recording `date, source_zip,
source_nc, cog, size_bytes` for every grid produced.

## Install

Requires Python 3.9+ and a GDAL-backed `rasterio` wheel (bundled).

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

## Usage

```bash
# Whole published archive (downloads on demand, ~210 GB output)
python run.py --year-start 2000 --year-end 2024

# A single month, writing a manifest
python run.py --year-start 2024 --year-end 2024 --month 1 --manifest manifest.csv

# Several specific months across a range
python run.py --year-start 2020 --year-end 2024 --month 6,7,8
```

| Option | Default | Meaning |
|---|---|---|
| `--year-start` / `--year-end` | — | Inclusive year range (required) |
| `--month` | all | Comma-separated months (e.g. `6,7,8`) |
| `--dtype` | `uint8` | `uint8` (×50, scale 0.02) · `uint16` (×1000, scale 0.001) · `float32` · `float64` |
| `--zip-dir` / `--nc-dir` / `--cog-dir` | `data/zips`, `data/nc`, `cogs` | Output locations |
| `--keep-nc` | off | Keep extracted NetCDFs (default deletes them after each COG) |
| `--overwrite` | off | Rewrite COGs that already exist |
| `--manifest PATH` | — | Append a CSV manifest |
| `--verbose` | off | Debug logging |

**Resumable & idempotent**: completed ZIPs are checksum-verified and skipped,
existing COGs are skipped unless `--overwrite`, and partial downloads resume via
HTTP range requests. Stop and re-run any time.

## Reading a subset

Because each file is internally tiled, a regional read only decodes the
overlapping tiles — no full-grid decompression.

```python
import numpy as np, rasterio
from rasterio.windows import from_bounds

with rasterio.open("cogs/AOD550/2024/AOD550_2024-01-15.tif") as src:
    # North China: lon 110–120°E, lat 35–42°N
    win = from_bounds(110, 35, 120, 42, transform=src.transform)
    raw = src.read(1, window=win)                 # uint8, 255 = nodata
    aod = np.where(raw == src.nodata, np.nan, raw * src.scales[0])  # → AOD
    print(np.nanmean(aod))                         # ≈ 0.19
```

Typical cold subset-read latencies: ~2 ms for a 1°×1° window, ~30 ms for a
22°×22° window.

## Storage & performance

Measured on the daily global grid (uint8, LZW 512²):

| | per day | full 2000–2024 archive (~9131 days) |
|---|---|---|
| Output size | ~22–24 MB | **~210 GB** |
| Conversion | ~9 s | ~22 h single-process |

Working disk stays small: one monthly ZIP (~3.4 GB) plus the day being
converted; NetCDFs are deleted after each COG unless `--keep-nc`.

## Coverage

The LGHAP v2 daily AOD product is published for **2000–2024**. The 2024 record
was uploaded 2025-07-14; **2025 is not yet released**. When a 2025 record
appears in the [`ecnu_lghap`](https://zenodo.org/communities/ecnu_lghap)
community, add its ID to `ZENODO_RECORDS` in `lghap_cog/config.py` — no other
change is needed. Requesting an unmapped year exits with a clear message.

## Project layout

```
lghap_cog/
  config.py     # per-year Zenodo record IDs, paths, GeoTIFF profile
  download.py   # Zenodo fetch: resume + size/md5 verification
  convert.py    # NetCDF → tiled LZW GeoTIFF (orientation, encoding)
  pipeline.py   # CLI orchestrator: stream a year/month range
scripts/
  probe_one_day.py  # smoke test: fetch one day, inspect schema, convert, report
run.py          # python run.py ... entrypoint
docs/DESIGN.md  # encoding/compression/tiling rationale + benchmarks
```

## Citation

If you use these data, cite the dataset and paper:

- Bai, K., Li, K., *et al.* **LGHAP v2: Global daily 1-km gap-free AOD grids.**
  Zenodo (one DOI per year, e.g. 2024 = `10.5281/zenodo.15880928`).
- Bai, K., Li, K., Shao, L., Li, X., Liu, C., Li, Z. (2024). **LGHAP v2: a global
  gap-free aerosol optical depth and PM2.5 concentration dataset since 2000
  derived via big Earth data analytics.** *Earth System Science Data*.
  `10.5194/essd-16-2425-2024`.

This converter is independent of the LGHAP authors. Source data is CC-BY-4.0.
