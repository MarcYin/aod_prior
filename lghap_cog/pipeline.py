"""Streaming pipeline: per month, download → unzip → COG → optional cleanup."""
from __future__ import annotations

import csv
import logging
import shutil
import sys
import zipfile
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

import click
import requests
from tqdm import tqdm

from .config import (
    DEFAULT_COG_DIR,
    DEFAULT_NC_DIR,
    DEFAULT_ZIP_DIR,
    ZENODO_RECORDS,
)
from .convert import convert_nc_to_cog, parse_date_from_filename
from .download import iter_year_zips

log = logging.getLogger("lghap_cog")


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def _extract_one(zf: zipfile.ZipFile, member: zipfile.ZipInfo, dest_dir: Path) -> Path:
    """Extract a single member, returning the local path (flattened to dest_dir)."""
    dest = dest_dir / Path(member.filename).name
    if dest.exists() and dest.stat().st_size == member.file_size:
        return dest
    dest_dir.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with zf.open(member) as src, tmp.open("wb") as out:
        shutil.copyfileobj(src, out, length=1 << 20)
    tmp.replace(dest)
    return dest


def process_month(
    zip_path: Path,
    nc_dir: Path,
    cog_dir: Path,
    keep_nc: bool,
    overwrite: bool,
    out_dtype: str,
    manifest_writer: csv.DictWriter | None,
) -> int:
    """Convert every daily .nc inside one monthly zip into a COG. Returns count."""
    n = 0
    with zipfile.ZipFile(zip_path) as zf:
        nc_members = [m for m in zf.infolist() if m.filename.lower().endswith(".nc")]
        for m in tqdm(nc_members, desc=zip_path.name, leave=False):
            nc_path = _extract_one(zf, m, nc_dir)
            try:
                cog_path = convert_nc_to_cog(
                    nc_path, cog_dir, overwrite=overwrite, out_dtype=out_dtype
                )
                if manifest_writer:
                    manifest_writer.writerow(
                        {
                            "date": parse_date_from_filename(nc_path),
                            "source_zip": zip_path.name,
                            "source_nc": nc_path.name,
                            "cog": str(cog_path.relative_to(cog_dir.parent)),
                            "size_bytes": cog_path.stat().st_size,
                        }
                    )
                n += 1
            finally:
                if not keep_nc and nc_path.exists():
                    nc_path.unlink()
    return n


@click.command()
@click.option("--year-start", type=int, required=True)
@click.option("--year-end", type=int, required=True, help="inclusive")
@click.option("--month", type=str, default=None, help="comma-separated months (1-12) to limit to")
@click.option("--zip-dir", type=click.Path(path_type=Path), default=DEFAULT_ZIP_DIR)
@click.option("--nc-dir", type=click.Path(path_type=Path), default=DEFAULT_NC_DIR)
@click.option("--cog-dir", type=click.Path(path_type=Path), default=DEFAULT_COG_DIR)
@click.option("--keep-nc/--no-keep-nc", default=False, help="keep daily .nc after COG built")
@click.option(
    "--dtype",
    "out_dtype",
    type=click.Choice(["uint8", "uint16", "float32", "float64"]),
    default="uint8",
    show_default=True,
    help=(
        "output band dtype. uint8 stores AOD*50 (scale=0.02, range 0..5.08); "
        "uint16 stores AOD*1000 (scale=0.001, range 0..65.534)."
    ),
)
@click.option("--overwrite", is_flag=True, help="rewrite COGs even when they already exist")
@click.option("--manifest", type=click.Path(path_type=Path), default=None, help="csv to append manifest rows to")
@click.option("--verbose", is_flag=True)
def run(
    year_start: int,
    year_end: int,
    month: str | None,
    zip_dir: Path,
    nc_dir: Path,
    cog_dir: Path,
    keep_nc: bool,
    out_dtype: str,
    overwrite: bool,
    manifest: Path | None,
    verbose: bool,
) -> None:
    """Process LGHAP v2 daily AOD NetCDFs into COGs for the given year range."""
    _setup_logging(verbose)
    years = list(range(year_start, year_end + 1))
    missing = [y for y in years if y not in ZENODO_RECORDS]
    if missing:
        click.echo(f"no Zenodo record on file for years: {missing}", err=True)
        click.echo(f"published coverage: {min(ZENODO_RECORDS)}-{max(ZENODO_RECORDS)}", err=True)
        sys.exit(2)

    months = None
    if month is not None:
        months = [int(x) for x in month.split(",") if x.strip()]

    session = requests.Session()

    manifest_ctx = manifest.open("a", newline="") if manifest else nullcontext()
    with manifest_ctx as mf:
        writer = None
        if manifest:
            writer = csv.DictWriter(
                mf,
                fieldnames=["date", "source_zip", "source_nc", "cog", "size_bytes"],
            )
            if manifest.stat().st_size == 0:
                writer.writeheader()

        t0 = datetime.now()
        total = 0
        for year in years:
            log.info("=== year %d ===", year)
            for yyyymm, zip_path in iter_year_zips(year, zip_dir, months=months, session=session):
                log.info("processing %s", zip_path.name)
                n = process_month(
                    zip_path,
                    nc_dir=nc_dir / str(year),
                    cog_dir=cog_dir,
                    keep_nc=keep_nc,
                    overwrite=overwrite,
                    out_dtype=out_dtype,
                    manifest_writer=writer,
                )
                log.info("%s → %d COGs", zip_path.name, n)
                total += n
        log.info("done — %d COGs in %s", total, datetime.now() - t0)


if __name__ == "__main__":
    run()
