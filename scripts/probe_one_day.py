"""Download Jan 2024 zip, extract day 1, inspect NetCDF, convert one COG, validate.

This is the smoke test: stops the pipeline at the smallest unit that proves the
NetCDF schema we assumed is correct before chewing through a whole month.
"""
from __future__ import annotations

import sys
import zipfile
from pathlib import Path

import requests
import xarray as xr

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from lghap_cog.config import DEFAULT_COG_DIR, DEFAULT_NC_DIR, DEFAULT_ZIP_DIR  # noqa: E402
from lghap_cog.convert import convert_nc_to_cog  # noqa: E402
from lghap_cog.download import download_zip, fetch_record  # noqa: E402

YEAR = 2024
RECORD_ID = 15880928
TARGET_ZIP_NAME = "LGHAP.Global_AOD.D001.M202401.zip"


def main() -> int:
    session = requests.Session()
    record = fetch_record(RECORD_ID, session=session)
    entry = next((f for f in record["files"] if f["key"] == TARGET_ZIP_NAME), None)
    if entry is None:
        print(f"could not find {TARGET_ZIP_NAME} on record {RECORD_ID}")
        return 1

    print(f"target: {entry['key']}  size={entry['size']/1e9:.2f} GB  md5={entry.get('checksum')}")
    zip_path = DEFAULT_ZIP_DIR / TARGET_ZIP_NAME
    download_zip(
        entry["links"]["self"],
        zip_path,
        expected_size=entry["size"],
        expected_md5=(entry.get("checksum") or "").removeprefix("md5:") or None,
        session=session,
    )
    print(f"zip ready: {zip_path}")

    with zipfile.ZipFile(zip_path) as zf:
        nc_members = sorted(
            (m for m in zf.infolist() if m.filename.lower().endswith(".nc")),
            key=lambda m: m.filename,
        )
        print(f"{len(nc_members)} NetCDF members in zip; first 3:")
        for m in nc_members[:3]:
            print("  ", m.filename, m.file_size)
        first = nc_members[0]
        nc_dir = DEFAULT_NC_DIR / str(YEAR)
        nc_dir.mkdir(parents=True, exist_ok=True)
        nc_path = nc_dir / Path(first.filename).name
        if not nc_path.exists():
            print(f"extracting {first.filename}...")
            with zf.open(first) as src, nc_path.open("wb") as out:
                while True:
                    chunk = src.read(1 << 20)
                    if not chunk:
                        break
                    out.write(chunk)
        print(f"nc extracted: {nc_path} ({nc_path.stat().st_size/1e6:.1f} MB)")

    with xr.open_dataset(nc_path) as ds:
        print("\n=== xarray.Dataset ===")
        print(ds)
        print("\n=== data_vars ===")
        for name, var in ds.data_vars.items():
            print(f"  {name}: shape={var.shape} dtype={var.dtype}")
            for k, v in var.attrs.items():
                print(f"    .{k} = {v!r}")
        print("\n=== coords ===")
        for name, var in ds.coords.items():
            print(f"  {name}: shape={var.shape} dtype={var.dtype}")
            if var.size > 0:
                print(f"    first/last: {var.values.flat[0]} / {var.values.flat[-1]}")

    print("\n=== converting to GeoTIFF ===")
    cog = convert_nc_to_cog(nc_path, DEFAULT_COG_DIR, overwrite=True)
    print(f"output: {cog} ({cog.stat().st_size/1e6:.1f} MB)")

    print("\n=== validating output ===")
    # Validate the structure we actually produce: a tiled, compressed,
    # georeferenced GeoTIFF (overviews are intentionally omitted, so the strict
    # rio-cogeo COG check does not apply — see docs/DESIGN.md §5). Prove a
    # spatial-subset read works, which is the whole point of the tiling.
    import rasterio
    from rasterio.windows import from_bounds

    with rasterio.open(cog) as src:
        win = from_bounds(110, 35, 120, 42, transform=src.transform)
        sub = src.read(1, window=win)
        ok = bool(
            src.crs
            and src.count == 1
            and src.is_tiled
            and src.compression is not None
            and src.block_shapes[0] == (512, 512)
            and sub.size > 0
        )
        print(
            f"crs={src.crs} tiled={src.is_tiled} block={src.block_shapes[0]} "
            f"compress={src.compression} dtype={src.dtypes[0]} "
            f"scale={src.scales} nodata={src.nodata}"
        )
        print(f"subset read {sub.shape} OK")
    print(f"valid={ok}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
