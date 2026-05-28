"""Static configuration: per-year Zenodo record IDs and path conventions.

Coverage published as of 2026-05-20: 2000-2024 (25 years).
2025 has not yet been released by the LGHAP team. When it appears under
https://zenodo.org/communities/ecnu_lghap, add its record id below.
"""
from __future__ import annotations

from pathlib import Path

# Zenodo record id per year for "LGHAP v2: Global daily 1-km gap-free AOD grids (YYYY)"
ZENODO_RECORDS: dict[int, int] = {
    2000: 8281206,
    2001: 8281216,
    2002: 8281218,
    2003: 8281222,
    2004: 8281226,
    2005: 8281228,
    2006: 8287125,
    2007: 8287129,
    2008: 8287133,
    2009: 8287995,
    2010: 8288389,
    2011: 8288395,
    2012: 8288397,
    2013: 8287207,
    2014: 8288387,
    2015: 8289613,
    2016: 8289615,
    2017: 8294100,
    2018: 8301364,
    2019: 8301367,
    2020: 8301375,
    2021: 8301379,
    2022: 12702534,
    2023: 12702676,
    2024: 15880928,
}

ZENODO_API = "https://zenodo.org/api/records/{record_id}"
ZIP_NAME_TEMPLATE = "LGHAP.Global_AOD.D001.M{yyyymm}.zip"

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ZIP_DIR = PROJECT_ROOT / "data" / "zips"
DEFAULT_NC_DIR = PROJECT_ROOT / "data" / "nc"
DEFAULT_COG_DIR = PROJECT_ROOT / "cogs"

# Output is a tiled LZW GeoTIFF without internal overviews. The COG driver
# always builds the pyramid (OVERVIEWS=AUTO|FORCE_USE_EXISTING) when the image
# is larger than the block size, so we use the plain GTiff driver instead and
# add tile/compression options explicitly. PREDICTOR=2 fits integer rasters;
# the converter swaps to PREDICTOR=3 automatically when dtype is float.
COG_PROFILE: dict[str, str | int | bool] = {
    "driver": "GTiff",
    "compress": "LZW",
    "tiled": True,
    "blockxsize": 512,
    "blockysize": 512,
    "num_threads": "ALL_CPUS",
    "bigtiff": "IF_SAFER",
}

AOD_VARIABLE_CANDIDATES = ("AOD", "AOD550", "aod", "aod550", "AOT", "Aerosol_Optical_Depth")
