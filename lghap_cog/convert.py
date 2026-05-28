"""NetCDF → Cloud-Optimized GeoTIFF conversion.

Each daily LGHAP v2 NetCDF holds a single 2-D AOD grid covering the global land area.
We extract that variable, attach an EPSG:4326 georeference derived from the lon/lat
coords, and write a tiled LZW-compressed COG with internal overviews.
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


def _orient_north_up(da: xr.DataArray, lat_name: str, lon_name: str) -> tuple[xr.DataArray, Any]:
    """Transpose to (lat, lon), flip lat to descending, return (da, transform)."""
    da = da.transpose(lat_name, lon_name)

    lat = da[lat_name].values
    lon = da[lon_name].values
    if lat[1] > lat[0]:  # ascending → flip so first row is north
        da = da.isel({lat_name: slice(None, None, -1)})
        lat = da[lat_name].values

    dlat = abs(float(lat[1] - lat[0]))
    dlon = abs(float(lon[1] - lon[0]))
    lat_top = float(lat[0]) + dlat / 2
    lat_bot = float(lat[-1]) - dlat / 2
    lon_left = float(lon[0]) - dlon / 2
    lon_right = float(lon[-1]) + dlon / 2
    transform = from_bounds(lon_left, lat_bot, lon_right, lat_top, lon.size, lat.size)
    return da, transform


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


def _encode_scaled_int(
    arr: np.ndarray, scale: float, fill: int, np_dtype: np.dtype
) -> np.ndarray:
    """AOD → scaled integer array, NaN → fill, out-of-range clipped to fill-1."""
    finite = np.isfinite(arr)
    out = np.full(arr.shape, fill, dtype=np_dtype)
    if finite.any():
        out[finite] = np.clip(np.rint(arr[finite] / scale), 0, fill - 1).astype(np_dtype)
    return out


def _encode(arr: np.ndarray, dtype: str) -> tuple[np.ndarray, Any | None, int, str]:
    """Return (encoded_array, nodata, predictor, dtype_str)."""
    if dtype == "float64":
        return arr.astype(np.float64, copy=False), float("nan"), 3, "float64"
    if dtype == "float32":
        return arr.astype(np.float32, copy=False), float("nan"), 3, "float32"
    if dtype == "uint16":
        return _encode_scaled_int(arr, UINT16_SCALE, UINT16_FILL, np.uint16), UINT16_FILL, 2, "uint16"
    if dtype == "uint8":
        return _encode_scaled_int(arr, UINT8_SCALE, UINT8_FILL, np.uint8), UINT8_FILL, 2, "uint8"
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

    with xr.open_dataset(nc_path, decode_coords="all") as ds:
        var = var_hint if (var_hint and var_hint in ds.data_vars) else _pick_aod_var(ds)
        da = _resolve_aod_dataarray(ds, var)
        lat_name, lon_name = _find_lat_lon_names(da)
        da, transform = _orient_north_up(da, lat_name, lon_name)
        arr_raw = da.values  # now (lat, lon), north-up
        nrows, ncols = arr_raw.shape

        arr, nodata, predictor, dtype_str = _encode(arr_raw, out_dtype)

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
