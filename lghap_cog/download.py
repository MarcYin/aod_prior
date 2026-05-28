"""Zenodo downloader with resume and checksum verification."""
from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Iterator

import requests
from tqdm import tqdm

from .config import ZENODO_API, ZENODO_RECORDS, ZIP_NAME_TEMPLATE

log = logging.getLogger(__name__)

CHUNK = 1 << 20  # 1 MiB


class DownloadError(RuntimeError):
    pass


def _md5(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(CHUNK), b""):
            h.update(block)
    return h.hexdigest()


def fetch_record(record_id: int, session: requests.Session | None = None) -> dict:
    s = session or requests.Session()
    r = s.get(ZENODO_API.format(record_id=record_id), timeout=60)
    r.raise_for_status()
    return r.json()


def file_entries_for_year(year: int, session: requests.Session | None = None) -> list[dict]:
    """Return Zenodo file entries (one per monthly zip) for the given year."""
    if year not in ZENODO_RECORDS:
        raise KeyError(f"No Zenodo record mapped for year {year}; update config.ZENODO_RECORDS")
    record = fetch_record(ZENODO_RECORDS[year], session=session)
    return record.get("files", [])


def download_zip(
    url: str,
    dest: Path,
    expected_size: int | None = None,
    expected_md5: str | None = None,
    session: requests.Session | None = None,
) -> Path:
    """Download with HTTP-range resume; verify by size and (when available) md5."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    s = session or requests.Session()

    if dest.exists() and expected_size is not None and dest.stat().st_size == expected_size:
        if expected_md5 and _md5(dest) != expected_md5:
            log.warning("md5 mismatch for existing %s — re-downloading", dest.name)
            dest.unlink()
        else:
            log.info("already complete: %s", dest.name)
            return dest

    headers: dict[str, str] = {}
    mode = "wb"
    pos = 0
    if dest.exists():
        pos = dest.stat().st_size
        if expected_size is not None and pos > expected_size:
            log.warning("local %s larger than expected, truncating", dest.name)
            dest.unlink()
            pos = 0
        else:
            headers["Range"] = f"bytes={pos}-"
            mode = "ab"

    with s.get(url, headers=headers, stream=True, timeout=120) as r:
        if r.status_code not in (200, 206):
            raise DownloadError(f"HTTP {r.status_code} for {url}")
        total = expected_size or (int(r.headers.get("Content-Length", 0)) + pos)
        with dest.open(mode) as f, tqdm(
            total=total, initial=pos, unit="B", unit_scale=True, desc=dest.name, leave=False
        ) as bar:
            for chunk in r.iter_content(chunk_size=CHUNK):
                if not chunk:
                    continue
                f.write(chunk)
                bar.update(len(chunk))

    if expected_size is not None and dest.stat().st_size != expected_size:
        raise DownloadError(f"size mismatch for {dest}: got {dest.stat().st_size}, expected {expected_size}")
    if expected_md5:
        actual = _md5(dest)
        if actual != expected_md5:
            raise DownloadError(f"md5 mismatch for {dest}: {actual} vs {expected_md5}")

    return dest


def iter_year_zips(
    year: int,
    out_dir: Path,
    months: Iterator[int] | None = None,
    session: requests.Session | None = None,
):
    """Yield (yyyymm:int, local_zip:Path) for every monthly zip of `year`.

    Downloads on demand; resumes partial files; validates checksums.
    """
    s = session or requests.Session()
    entries = file_entries_for_year(year, session=s)
    wanted_months = set(months) if months is not None else set(range(1, 13))

    for entry in entries:
        key = entry["key"]
        if not key.endswith(".zip"):
            continue
        try:
            yyyymm = int(key.split(".M")[1].split(".zip")[0])
        except (IndexError, ValueError):
            log.warning("could not parse month from %s", key)
            continue
        month = yyyymm % 100
        if month not in wanted_months:
            continue

        url = entry["links"]["self"]
        size = entry.get("size")
        md5 = (entry.get("checksum") or "").removeprefix("md5:") or None
        dest = out_dir / ZIP_NAME_TEMPLATE.format(yyyymm=yyyymm)
        download_zip(url, dest, expected_size=size, expected_md5=md5, session=s)
        yield yyyymm, dest
