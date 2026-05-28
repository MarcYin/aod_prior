# Design notes

Rationale and benchmarks behind the conversion choices. All numbers are measured
on the global daily grid (36000 × 12000) for 2024-01-01 unless noted.

## 1. Source data

Each daily NetCDF holds one variable, `AOD` (AOD at 550 nm), with:

- on-disk dtype **`uint16`**, `scale_factor = 0.001`, `add_offset = 0`,
  `_FillValue = 65535` → physical AOD = `raw × 0.001`
- dimension order **`(lon, lat)`** — transposed from the usual `(lat, lon)`
- latitude **ascending** (−58° → 62°), so rows must be flipped for north-up
- HDF5 chunks of **(36, 12)** with zlib level 9 + shuffle → ~10⁶ tiny chunks/file
- ~121 M valid land pixels, ~311 M `NaN`/fill (ocean, poles) per grid

Two of these (transposed dims, ascending lat) are easy to get wrong and silently
produce a flipped/mirrored grid — see §6.

## 2. Output encoding (`--dtype`)

Measured at the production profile (LZW, 512² tiles, no overviews):

| dtype | size/day | encode | max err | mean err | notes |
|---|---|---|---|---|---|
| **uint8** (default) | **24.1 MB** | 11 s | 0.0100 | 0.0050 | `×50`, scale 0.02, fill 255, AOD 0–5.08 |
| uint16 | 109.9 MB | 12 s | 0.0000 | 0.0000 | `×1000`, scale 0.001 — **lossless passthrough** of source |
| float32 | 378.7 MB | 13 s | 0.0000 | 0.0000 | lossless for AOD precision |
| float64 | 885.4 MB | 16 s | 0.0000 | 0.0000 | bit-exact |

**Why `uint8` is the default.** The actual AOD distribution on a representative
day: median 0.16, mean 0.19, 99.99th percentile 2.16, max ≈ 4.0. A `uint8` with
`scale_factor = 0.02` spans 0–5.08 with **zero clipping** and a quantization
error of ≤ 0.02 — finer than the retrieval uncertainty of satellite AOD
(~0.05). That buys a 4.5× size reduction over the lossless `uint16` passthrough
for no practically meaningful loss.

Use `--dtype uint16` for a bit-exact copy of the source values (it is genuinely
lossless here because the source is already `uint16` scale 0.001), or
`float32`/`float64` if a downstream consumer cannot apply a `scale_factor`.

`scale_factor`/`add_offset` are written both as GeoTIFF tags and as GDAL band
scale/offset, so `rasterio` (`src.scales`) and `gdal_translate -unscale` recover
physical AOD automatically.

## 3. Compression: LZW

Lossless codecs benchmarked (uint8, predictor 2, 512² tiles); read times are
**cold** (fresh open, single window):

| codec | size | write | full read | 1°×1° subset | compatibility |
|---|---|---|---|---|---|
| **LZW** (chosen) | 24.1 MB | 0.3 s | 1600 ms | 2.5 ms | universal |
| DEFLATE z9 | 23.8 MB | 29 s | 1112 ms | — | universal |
| ZSTD L9 | 24.6 MB | 0.7 s | 1115 ms | — | GDAL ≥ 2.3 |
| ZSTD L17 | 21.3 MB | 4.2 s | ~1100 ms | — | GDAL ≥ 2.3 |
| ZSTD L22 | 21.1 MB | 21 s | ~1080 ms | — | GDAL ≥ 2.3 |

**ZSTD L17 is objectively the strongest** — ~12 % smaller *and* ~30 % faster
reads — but requires GDAL ≥ 2.3 in the reader. **LZW was chosen for universal
compatibility**; switching is a one-line change in `config.py`
(`compress`, add `zstd_level`).

### Why not JPEG / JPEG 2000

Image codecs are a poor fit for a single-band, fill-dominated scientific grid:

- **Baseline JPEG** (GeoTIFF `COMPRESS=JPEG`) is lossy DCT — there is no true
  lossless JPEG in the GTiff driver. At quality 100 it was **27.7 MB (larger
  than LZW)**, altered 6.4 % of land pixels, and **corrupted 76 k ocean pixels**
  by bleeding the 255-fill across coastlines (DCT has no nodata concept).
- **JPEG 2000 lossless** (reversible wavelet) is genuinely lossless and 6 %
  smaller (22.7 MB), but cold subset reads are **slower** than LZW
  (e.g. 1°×1°: 11 ms vs 2.6 ms; 22°×22°: 62 ms vs 33 ms), it is **not a COG**,
  and needs the OpenJPEG driver. Counter-intuitively, *smaller* JP2 tiles make
  it worse (256² → 25.5 MB and 590 ms for a 22° window) because OpenJPEG pays
  heavy per-tile decode overhead — the opposite of GeoTIFF tiling.

## 4. Internal tiling: 512 × 512

Cold subset reads by window size (LZW, uint8):

| block | size | 0.5° (50px) | 1° (100px) | 5° (500px) | 22° (2200px) |
|---|---|---|---|---|---|
| 128 | 31.0 MB | 0.2 ms | 0.5 ms | 2.6 ms | 31 ms |
| 256 | 26.2 MB | 0.5 ms | 0.7 ms | 3.4 ms | 34 ms |
| **512** | **24.1 MB** | 1.4 ms | 2.5 ms | 5.2 ms | 33 ms |
| 1024 | 23.2 MB | 5.4 ms | 9.7 ms | 18.7 ms | 43 ms |

Smaller tiles read tiny windows faster but compress worse (LZW has less data per
tile). 512² is the sweet spot: subset reads are already single-digit ms while
keeping files ~9 % smaller than 256². 128² costs +29 % size for sub-ms gains.

## 5. No internal overviews

A full overview pyramid (2,4,…,128) adds **~31 % to file size** (the 2× and 4×
levels dominate, each level being ¼ of the previous). Across the archive that is
~90 GB spent solely on overviews.

The only thing overviews buy is fast *zoomed-out* reads: a whole-world preview
is 2.7 ms with overviews vs ~1.5 s without (full base scan). For a daily 1-km
product the dominant access patterns — point/region time series (native-res
tile reads) — never touch overviews, so they are **omitted by default**.

Consequence: these are tiled GeoTIFFs with a cloud-optimized internal layout but
are **not strict COGs** (the COG spec/validator require overviews for large
rasters). To produce strict COGs, switch `config.COG_PROFILE` back to
`driver="COG"` with `overviews="AUTO"`.

## 6. Orientation

The source is `(lon, lat)` with ascending latitude. The converter:

1. reads coords (cheap) and builds a north-up EPSG:4326 transform from cell
   centres (top = max lat, left = min lon);
2. transposes the raw array to `(lat, lon)` and flips rows when lat is ascending
   — both done with **numpy** on the compact integer array (see §7).

Verified by reading known city pixels back from the COG (Beijing, Delhi, LA,
Cairo) and by a full-array compare against the xarray-decoded source: 0 NaN
mismatches across 311 M fill pixels, max error within the encoding bound.

## 7. Performance: avoid float64 inflation (~10×)

The first implementation took **~90 s per daily grid**. Profiling showed the
cost was *not* I/O:

- xarray was decoding the on-disk `uint16` to **float64** (0.86 GB → 3.46 GB),
- and the transpose-to-north-up was driven through xarray's lazy `.values`,
  forcing a cache-hostile strided copy across that inflated 3.46 GB array
  (83 s of the 90 s).

Fix:

- open with `mask_and_scale=False` to keep the compact `uint16` in memory;
- reorient with a plain numpy transpose/flip on the small array;
- re-encode from the raw integers over the **valid subset only** (no
  full-resolution float materialisation);
- write LZW with `NUM_THREADS=ALL_CPUS`.

Result: **~9 s per grid** end-to-end, identical NaN handling and error bounds.
For the full archive this is ~22 h instead of ~9 days single-process.

## 8. Coverage & extension

Published coverage is **2000–2024**; the 2024 record was uploaded 2025-07-14 and
**2025 is not yet released**. `config.ZENODO_RECORDS` maps one Zenodo record ID
per year. To add a year, append its record ID — the downloader reads the file
list (monthly zips, sizes, md5) straight from the Zenodo API. Requesting an
unmapped year exits with code 2 and a message listing the available range.

## Storage summary

At the default `uint8` profile: ~22–24 MB/day → **~210 GB** for the full
2000–2024 archive (~9131 days). Working disk stays small — one monthly ZIP
(~3.4 GB) plus the current day; NetCDFs are deleted after each COG unless
`--keep-nc`.
