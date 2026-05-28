"""NetCDF → tiled LZW GeoTIFF conversion.

Each daily LGHAP v2 NetCDF holds a single 2-D AOD grid (stored on disk as
zlib-compressed uint16 in (lon, lat) order) covering the global land area. We
read it in its compact native dtype, reorient it to a north-up (lat, lon) grid
with numpy, attach an EPSG:4326 georeference derived from the lon/lat coords,
and write a 512x512-tiled LZW GeoTIFF (no internal overviews) for fast subsets.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

import numpy as np
import rasterio
import rioxarray  # noqa: F401  -- registers .rio accessor on xarray DataArrays
import xarray as xr
from rasterio.transform import from_bounds

from .config import AOD_VARIABLE_CANDIDATES, COG_PROFILE

log = logging.getLogger(__name__)

DATE_RE = re.compile(r"(\d{8})")  # finds YYYYMMDD in the filename


class ConversionError(RuntimeError):
    pass


def parse_date_from_filename(path: Path) -> str:
    """Return YYYY-MM-DD from a LGHAP daily filename like LGHAP_AOD_20240115.nc."""
    m = DATE_RE.search(path.stem)
    if not m:
        raise ConversionError(f"no YYYYMMDD found in filename: {path.name}")
    d = m.group(1)
    return f"{d[0:4]}-{d[4:6]}-{d[6:8]}"


def _pick_aod_var(ds: xr.Dataset) -> str:
    for name in AOD_VARIABLE_CANDIDATES:
        if name in ds.data_vars:
            return name
    # Fallback: pick the first 2-D float/int variable that isn't a coord.
    for name, var in ds.data_vars.items():
        if var.ndim >= 2 and np.issubdtype(var.dtype, np.number):
            log.warning("no canonical AOD name found; using %s", name)
            return name
    raise ConversionError(f"no AOD variable in dataset; data_vars={list(ds.data_vars)}")


def _find_lat_lon_names(obj: xr.DataArray | xr.Dataset) -> tuple[str, str]:
    lat = next((n for n in ("lat", "latitude", "y") if n in obj.coords), None)
    lon = next((n for n in ("lon", "longitude", "x") if n in obj.coords), None)
    if lat is None or lon is None:
        raise ConversionError(f"missing lat/lon coords; have {list(obj.coords)}")
    return lat, lon


def _transform_from_coords(lat: np.ndarray, lon: np.ndarray) -> tuple[Any, bool]:
    """Build an EPSG:4326 transform from coord centres.

    Returns (transform, lat_is_ascending). The transform always describes a
    north-up grid (row 0 = northernmost), so callers must flip the data rows
    when lat_is_ascending is True.
    """
    ascending = bool(lat[1] > lat[0])
    dlat = abs(float(lat[1] - lat[0]))
    dlon = abs(float(lon[1] - lon[0]))
    lat_hi = max(float(lat[0]), float(lat[-1])) + dlat / 2
    lat_lo = min(float(lat[0]), float(lat[-1])) - dlat / 2
    lon_left = float(lon[0]) - dlon / 2
    lon_right = float(lon[-1]) + dlon / 2
    transform = from_bounds(lon_left, lat_lo, lon_right, lat_hi, lon.size, lat.size)
    return transform, ascending


def _orient_to_lat_lon(
    raw: np.ndarray, dims: tuple[str, ...], lat_name: str, ascending: bool
) -> np.ndarray:
    """Reorder a native-order array to a contiguous north-up (lat, lon) grid.

    Done with numpy on the raw (small-dtype) array rather than via xarray's
    lazy ``.values`` on a decoded float64 array — the latter forces a
    cache-hostile strided copy and is ~7x slower for these grids.
    """
    if dims.index(lat_name) != 0:  # source is (lon, lat) → transpose to (lat, lon)
        raw = raw.T
    if ascending:  # make row 0 the northernmost
        raw = raw[::-1]
    return np.ascontiguousarray(raw)


def _resolve_aod_dataarray(ds: xr.Dataset, var: str) -> xr.DataArray:
    da = ds[var]
    # Squeeze any singleton time/band dim so we end up with a clean 2-D grid.
    da = da.squeeze(drop=True)
    if da.ndim != 2:
        raise ConversionError(f"expected 2-D AOD grid, got shape {da.shape}")
    return da


UINT8_SCALE = 0.02   # uint8 covers AOD 0..5.08  (max observed ≈ 4 globally)
UINT8_FILL = 255
UINT16_SCALE = 0.001  # uint16 covers AOD 0..65.534
UINT16_FILL = 65535


def _valid_mask(raw: np.ndarray, src_fill: Any) -> np.ndarray:
    """Boolean mask of real (non-fill, finite) source pixels."""
    if src_fill is None or (isinstance(src_fill, float) and np.isnan(src_fill)):
        if np.issubdtype(raw.dtype, np.floating):
            return np.isfinite(raw)
        return np.ones(raw.shape, dtype=bool)
    valid = raw != src_fill
    if np.issubdtype(raw.dtype, np.floating):
        valid &= np.isfinite(raw)
    return valid


def _encode(
    raw: np.ndarray,
    src_scale: float,
    src_offset: float,
    src_fill: Any,
    dtype: str,
) -> tuple[np.ndarray, Any | None, int, str]:
    """Re-encode the raw source grid into the requested output dtype.

    ``raw`` holds the on-disk integer (or float) values; physical AOD is
    ``raw * src_scale + src_offset``. Work happens on the valid subset only so
    we never materialise a full-resolution float64 grid.
    Returns (encoded_array, nodata, predictor, dtype_str).
    """
    valid = _valid_mask(raw, src_fill)

    def phys(sel: np.ndarray) -> np.ndarray:  # physical AOD for selected pixels
        out = sel.astype(np.float32)
        if src_scale != 1.0:
            out *= np.float32(src_scale)
        if src_offset != 0.0:
            out += np.float32(src_offset)
        return out

    if dtype in ("float32", "float64"):
        npdt = np.float32 if dtype == "float32" else np.float64
        out = np.full(raw.shape, np.nan, dtype=npdt)
        out[valid] = raw[valid].astype(npdt) * src_scale + src_offset
        return out, float("nan"), 3, dtype

    if dtype == "uint16":
        # Pass through untouched when the source already uses this exact encoding.
        if (
            raw.dtype == np.uint16
            and abs(src_scale - UINT16_SCALE) < 1e-12
            and src_offset == 0.0
            and src_fill == UINT16_FILL
        ):
            return raw, UINT16_FILL, 2, "uint16"
        out = np.full(raw.shape, UINT16_FILL, dtype=np.uint16)
        out[valid] = np.clip(np.rint(phys(raw[valid]) / UINT16_SCALE), 0, UINT16_FILL - 1).astype(np.uint16)
        return out, UINT16_FILL, 2, "uint16"

    if dtype == "uint8":
        out = np.full(raw.shape, UINT8_FILL, dtype=np.uint8)
        out[valid] = np.clip(np.rint(phys(raw[valid]) / UINT8_SCALE), 0, UINT8_FILL - 1).astype(np.uint8)
        return out, UINT8_FILL, 2, "uint8"

    raise ConversionError(f"unsupported dtype: {dtype}")


def _scale_for(dtype: str) -> float | None:
    return {"uint8": UINT8_SCALE, "uint16": UINT16_SCALE}.get(dtype)


def convert_nc_to_cog(
    nc_path: Path,
    cog_dir: Path,
    var_hint: str | None = None,
    overwrite: bool = False,
    out_dtype: str = "uint8",
) -> Path:
    """Convert one daily LGHAP NetCDF into a COG. Returns the COG path.

    out_dtype:
      - uint8 (default):  AOD * 50  with scale_factor=0.02;  fill=255.
                          valid range 0..254 → AOD 0..5.08, error ≤ 0.02.
      - uint16:           AOD * 1000 with scale_factor=0.001; fill=65535.
                          valid range 0..65534 → AOD 0..65.534, error ≤ 0.001.
      - float32:          lossless for AOD precision.
      - float64:          bit-perfect copy of source values.
    """
    date = parse_date_from_filename(nc_path)
    year = date[:4]
    out = cog_dir / "AOD550" / year / f"AOD550_{date}.tif"
    if out.exists() and not overwrite:
        log.info("skip existing %s", out.name)
        return out

    out.parent.mkdir(parents=True, exist_ok=True)

    # mask_and_scale=False keeps the data in its compact on-disk dtype (uint16)
    # instead of decoding to float64 — 4x less memory bandwidth through the
    # transpose and encode steps.
    with xr.open_dataset(nc_path, mask_and_scale=False, decode_coords="all") as ds:
        var = var_hint if (var_hint and var_hint in ds.data_vars) else _pick_aod_var(ds)
        da = _resolve_aod_dataarray(ds, var)
        lat_name, lon_name = _find_lat_lon_names(da)

        lat = da[lat_name].values
        lon = da[lon_name].values
        transform, ascending = _transform_from_coords(lat, lon)

        src_scale = float(da.attrs.get("scale_factor", da.encoding.get("scale_factor", 1.0)))
        src_offset = float(da.attrs.get("add_offset", da.encoding.get("add_offset", 0.0)))
        src_fill = da.attrs.get(
            "_FillValue", da.attrs.get("missing_value", da.encoding.get("_FillValue"))
        )

        raw = _orient_to_lat_lon(da.values, da.dims, lat_name, ascending)
        arr, nodata, predictor, dtype_str = _encode(raw, src_scale, src_offset, src_fill, out_dtype)
        nrows, ncols = arr.shape

        profile: dict[str, Any] = {
            **COG_PROFILE,
            "width": ncols,
            "height": nrows,
            "count": 1,
            "dtype": dtype_str,
            "crs": "EPSG:4326",
            "transform": transform,
            "predictor": predictor,
            "nodata": nodata,
        }

        tags = {
            "TIFFTAG_DATETIME": date,
            "source": nc_path.name,
            "variable": var,
            "dataset": "LGHAP v2 daily 1-km gap-free AOD",
            "doi": "10.5194/essd-16-2425-2024",
        }
        scale = _scale_for(out_dtype)
        if scale is not None:
            tags["scale_factor"] = str(scale)
            tags["add_offset"] = "0"
        for k in ("units", "long_name"):
            if k in da.attrs:
                tags[k] = str(da.attrs[k])

        tmp = out.with_suffix(".tif.tmp")
        with rasterio.open(tmp, "w", **profile) as dst:
            dst.write(arr, 1)
            if scale is not None:
                # store scale/offset as standard GDAL band metadata so
                # `gdal_translate -unscale` and rio.read(masked=True) work
                dst.scales = (scale,)
                dst.offsets = (0.0,)
            dst.update_tags(**tags)
        tmp.replace(out)

    return out
