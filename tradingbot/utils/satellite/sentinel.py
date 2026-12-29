"""Sentinel-2 L2A ship counting fetcher for ports/straits.

Ported from ``scripts/onetime_satellite_ideas/ships.py`` without the ``mgrs``
package (tiles are hardcoded per area). ``rasterio`` is imported inside
``read_cog_window`` only so non-satellite imports never load it.

``fujairah`` and ``hormuz`` are stored only; only ``la_long_beach`` drives a bot.
"""

from __future__ import annotations

import calendar
import logging
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

import numpy as np
import requests
from scipy import ndimage

from tradingbot.utils.satellite import store
from tradingbot.utils.satellite.rules import SENTINEL2_SOURCE, SHIPS_REGION, SHIPS_VARIABLE, TRUTH_DIR

logger = logging.getLogger(__name__)

SENTINEL2_BUCKET_URL = "https://sentinel-cogs.s3.us-west-2.amazonaws.com"
SHIP_AREAS: dict[str, dict[str, Any]] = {
    SHIPS_REGION: {
        "box": (-118.27, 33.60, -118.02, 33.75),
        "tiles": ("11SLT", "11SMT"),
    },
    "fujairah": {
        "box": (56.38, 25.12, 56.55, 25.35),
        "tiles": ("40RDN", "40RDP"),
    },
    "hormuz": {
        "box": (56.25, 26.30, 56.65, 26.65),
        "tiles": ("40RDQ",),
    },
}
# Hormuz is left out: with no stored mask it needs 2.5 GB, over the job's limit.
DEFAULT_AREAS: tuple[str, ...] = (SHIPS_REGION, "fujairah")

MIN_PX = 20
MAX_PX = 800
RISE = 500
MIN_ELONGATION = 2.5
MAX_NODATA_SHARE = 0.02
MAX_CLOUD_SHARE = 0.05
LAND_THRESHOLD = 600
LAND_DILATE_ITERS = 5
LAND_SAMPLE_SCENES = 15
LAND_LOOKBACK_MONTHS = 6

HttpGet = Callable[..., Any]
CogReadFn = Callable[[str, tuple[float, float, float, float]], np.ndarray]


@dataclass
class ShipsCaptureResult:
    """Summary of one Sentinel-2 ship-counting capture run."""

    rows: int = 0
    due: bool = False
    areas_ok: int = 0
    failed: list[str] = field(default_factory=list)


def _default_get(url: str, *, params: dict[str, str] | None = None, timeout: int = 60) -> Any:
    for attempt in range(3):
        try:
            resp = requests.get(url, params=params, timeout=timeout)
            resp.raise_for_status()
            return resp
        except Exception:
            if attempt == 2:
                raise


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def parse_s3_prefixes_xml(xml_text: str) -> tuple[list[str], str | None]:
    """Parse S3 ListObjectsV2 XML ``CommonPrefixes`` matching ``_L2A/`` and next token."""
    root = ET.fromstring(xml_text)
    prefixes: list[str] = []
    truncated = False
    next_token: str | None = None
    for elem in root.iter():
        tag = _local_tag(elem.tag)
        if tag == "Prefix" and elem.text and elem.text.endswith("_L2A/"):
            prefixes.append(elem.text)
        elif tag == "IsTruncated" and elem.text:
            truncated = elem.text.strip().lower() == "true"
        elif tag == "NextContinuationToken" and elem.text:
            next_token = elem.text.strip()
    return prefixes, (next_token if truncated and next_token else None)


def months_in_range(start: date, end: date) -> list[tuple[int, int]]:
    """Return ``(year, month)`` tuples covering ``[start, end]``."""
    out: list[tuple[int, int]] = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        out.append((y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def previous_month_bounds(ref: date) -> tuple[date, date]:
    """Return ``(first_day, last_day)`` of the calendar month before ``ref``."""
    y, m = (ref.year - 1, 12) if ref.month == 1 else (ref.year, ref.month - 1)
    last_day = calendar.monthrange(y, m)[1]
    return date(y, m, 1), date(y, m, last_day)


def _subtract_months(d: date, months: int) -> date:
    total = d.year * 12 + (d.month - 1) - months
    return date(total // 12, total % 12 + 1, 1)


def _scene_date_from_key(prefix: str) -> date | None:
    token = prefix.rstrip("/").split("/")[-1].split("_")[2]
    if len(token) < 8 or not token[:8].isdigit():
        return None
    return date(int(token[:4]), int(token[4:6]), int(token[6:8]))


def list_area_scenes(
    area: str,
    start: date,
    end: date,
    *,
    http_get: HttpGet | None = None,
) -> dict[date, list[str]]:
    """List Sentinel-2 L2A scene prefixes grouped by scene date for ``area``."""
    getter = http_get or _default_get
    tiles = SHIP_AREAS[area]["tiles"]
    keys: dict[date, list[str]] = {}
    for tile in tiles:
        # One scene per tile and day: a reprocessed copy (_1_) replaces the first, as in the study.
        per_tile: dict[date, str] = {}
        utm = int(tile[:2])
        lat_band = tile[2]
        square = tile[3:5]
        for year, month in months_in_range(start, end):
            prefix = f"sentinel-s2-l2a-cogs/{utm}/{lat_band}/{square}/{year}/{month}/"
            token: str | None = None
            seen_tokens: set[str] = set()
            while True:
                params = {"list-type": "2", "prefix": prefix, "delimiter": "/"}
                if token:
                    params["continuation-token"] = token
                resp = getter(f"{SENTINEL2_BUCKET_URL}/", params=params, timeout=60)
                prefixes, next_token = parse_s3_prefixes_xml(resp.text)
                for p in prefixes:
                    scene_dt = _scene_date_from_key(p)
                    if scene_dt is not None and start <= scene_dt <= end:
                        per_tile[scene_dt] = p
                if not next_token or next_token in seen_tokens:
                    break
                seen_tokens.add(next_token)
                token = next_token
        for d, prefix in per_tile.items():
            keys.setdefault(d, []).append(prefix)
    return dict(sorted(keys.items()))


def read_cog_window(url: str, box: tuple[float, float, float, float]) -> np.ndarray:
    """Read a bounding-box window from a GeoTIFF/COG URL using rasterio."""
    import rasterio
    from rasterio.warp import transform_bounds
    from rasterio.windows import from_bounds

    env = rasterio.Env(
        GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
        CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif",
        GDAL_HTTP_TIMEOUT=60,  # the default is to wait forever
        GDAL_HTTP_MAX_RETRY=2,
    )
    with env, rasterio.open(url) as dataset:
        bounds = transform_bounds("EPSG:4326", dataset.crs, *box)
        win = from_bounds(*bounds, dataset.transform).round_offsets().round_lengths()
        return dataset.read(1, window=win, boundless=True, fill_value=0)


def is_clear_scene(scl: np.ndarray) -> bool:
    """Return True if SCL has low nodata and low cloud/cirrus share."""
    if scl.size == 0:
        return False
    if float((scl == 0).mean()) > MAX_NODATA_SHARE:
        return False
    return not (float(np.isin(scl, [8, 9, 10]).mean()) > MAX_CLOUD_SHARE)


def baseline_offset(properties: Mapping[str, Any]) -> int:
    """Return the Sentinel-2 processing baseline reflectance offset (0 or 1000)."""
    if properties.get("earthsearch:boa_offset_applied"):
        return 0
    if str(properties.get("s2:processing_baseline", "0")) < "04":
        return 0
    return 1000


def apply_baseline_offset(nir: np.ndarray, offset: int) -> np.ndarray:
    """Subtract processing baseline offset and clip to uint16."""
    return np.clip(nir.astype(np.int32) - offset, 0, 65535).astype(np.uint16)


def build_land_mask(
    nir_stack: Sequence[np.ndarray],
    *,
    threshold: int = LAND_THRESHOLD,
    dilate_iters: int = LAND_DILATE_ITERS,
) -> np.ndarray:
    """Build a dilated land mask from pixels bright in the temporal median NIR."""
    if not nir_stack:
        raise ValueError("Cannot build land mask from empty scene stack")
    median_img = np.median(np.stack(nir_stack), axis=0)
    return ndimage.binary_dilation(median_img > threshold, iterations=dilate_iters)


def count_ships(
    nir: np.ndarray,
    land: np.ndarray,
    *,
    min_px: int = MIN_PX,
    max_px: int = MAX_PX,
    rise: int = RISE,
    min_elongation: float = MIN_ELONGATION,
) -> dict[str, int]:
    """Count elongated bright vessel blobs over open water."""
    water = nir[~land]
    if water.size == 0:
        return {"ships": 0, "any_shape": 0, "big_blobs": 0}
    mask = (nir > np.median(water) + rise) & ~land
    lab, _ = ndimage.label(mask, structure=np.ones((3, 3)))
    size = np.bincount(lab.ravel())[1:]
    ships = 0
    for idx, sl in enumerate(ndimage.find_objects(lab), 1):
        if sl is None or not (min_px <= size[idx - 1] <= max_px):
            continue
        coords = np.array(np.nonzero(lab[sl] == idx))
        if coords.shape[1] < 2:
            continue
        ev = np.linalg.eigvalsh(np.cov(coords) + np.eye(2) / 12.0)
        if ev[0] > 0.0 and np.sqrt(ev[1] / ev[0]) >= min_elongation:
            ships += 1
    return {
        "ships": int(ships),
        "any_shape": int(((size >= min_px) & (size <= max_px)).sum()),
        "big_blobs": int((size > max_px).sum()),
    }


def load_scene(
    keys: Sequence[str],
    box: tuple[float, float, float, float],
    *,
    http_get: HttpGet | None = None,
    read_fn: CogReadFn | None = None,
) -> tuple[date, np.ndarray] | None:
    """Load and mosaic one day's Sentinel-2 scene tiles; return ``None`` if cloudy/unusable."""
    getter = http_get or _default_get
    reader = read_fn or read_cog_window
    try:
        scl_stack = [reader(f"{SENTINEL2_BUCKET_URL}/{k}SCL.tif", box) for k in keys]
        scl = np.max(scl_stack, axis=0)
        if not is_clear_scene(scl):
            return None
        name = keys[0].rstrip("/").split("/")[-1]
        meta_resp = getter(f"{SENTINEL2_BUCKET_URL}/{keys[0]}{name}.json", timeout=60)
        props = (meta_resp.json() if hasattr(meta_resp, "json") else meta_resp).get("properties", {})
        offset = baseline_offset(props)
        nir_stack = [reader(f"{SENTINEL2_BUCKET_URL}/{k}B08.tif", box) for k in keys]
        nir = np.max(nir_stack, axis=0)
        scene_dt = _scene_date_from_key(keys[0])
        if scene_dt is None:
            return None
        return scene_dt, apply_baseline_offset(nir, offset)
    except Exception as exc:
        logger.warning("Sentinel-2 scene load failed for %s: %s", keys[0], exc)
        return None


def load_land_mask(area: str) -> np.ndarray | None:
    """The stored land mask for ``area``, built as the study built it (2019-2022 scenes).

    Counts are compared with the study's 2019 medians, so the mask must not move
    with the dates being fetched.
    """
    path = TRUTH_DIR / f"land_{area}.npz"
    if not path.exists():
        return None
    with np.load(path) as data:
        return data["land"]


def fetch_area_ships(
    area: str,
    start: date,
    end: date,
    *,
    land_lookback_months: int = LAND_LOOKBACK_MONTHS,
    http_get: HttpGet | None = None,
    read_fn: CogReadFn | None = None,
) -> list[dict[str, Any]]:
    """Count vessels for all clear scenes of ``area`` within ``[start, end]``."""
    box = SHIP_AREAS[area]["box"]
    # Injected readers (tests) use their own image sizes, so they build a mask.
    land = load_land_mask(area) if read_fn is None else None
    lookback = 0 if land is not None else land_lookback_months
    mask_start = _subtract_months(start, lookback) if lookback > 0 else start
    all_scenes = list_area_scenes(area, mask_start, end, http_get=http_get)
    target_days = [d for d in sorted(all_scenes) if start <= d <= end]
    if not target_days:
        return []

    def _load(d: date) -> tuple[date, np.ndarray] | None:
        return load_scene(all_scenes[d], box, http_get=http_get, read_fn=read_fn)

    use_serial = http_get is not None or read_fn is not None
    cache: dict[date, np.ndarray] = {}
    if land is None:
        sample_pool = sorted(all_scenes)
        stride = max(len(sample_pool) // 40, 1)
        sample_days = sample_pool[::stride]

        if use_serial:
            loaded_samples = [v for v in (_load(d) for d in sample_days) if v is not None]
        else:
            with ThreadPoolExecutor(max_workers=8) as ex:
                loaded_samples = [v for v in ex.map(_load, sample_days) if v is not None]

        # Prefer target scenes already loaded in sample cache to avoid re-reading COGs.
        cache = dict(loaded_samples)
        sample_imgs = [arr for _, arr in loaded_samples[:LAND_SAMPLE_SCENES]]

        # If the strided pass yielded too few clear scenes, top up from remaining recent days.
        if len(sample_imgs) < LAND_SAMPLE_SCENES:
            for d in reversed(sample_pool):
                if d in cache:
                    continue
                loaded = _load(d)
                if loaded is not None:
                    cache[loaded[0]] = loaded[1]
                    sample_imgs.append(loaded[1])
                    if len(sample_imgs) >= LAND_SAMPLE_SCENES:
                        break

        if not sample_imgs:
            return []

        land = build_land_mask(sample_imgs)

    def _count(d: date) -> dict[str, Any] | None:
        # Images outside the mask sample are dropped once counted, to keep memory flat.
        nir = cache.get(d)
        if nir is None:
            loaded = _load(d)
            if loaded is None:
                return None
            nir = loaded[1]
        if nir.shape != land.shape:
            logger.warning("Sentinel-2 shape mismatch for %s %s: %s vs %s", area, d, nir.shape, land.shape)
            return None
        ships = count_ships(nir, land)["ships"]
        return {"region": area, "variable": SHIPS_VARIABLE, "obs_date": d, "value": float(ships)}

    if use_serial:
        counted = [_count(d) for d in target_days]
    else:
        with ThreadPoolExecutor(max_workers=8) as ex:
            counted = list(ex.map(_count, target_days))
    return [row for row in counted if row is not None]


def capture_ships(
    *,
    start: date | None = None,
    end: date | None = None,
    areas: Sequence[str] | None = None,
    backfill: bool = False,
    http_get: HttpGet | None = None,
    read_fn: CogReadFn | None = None,
) -> ShipsCaptureResult:
    """Capture Sentinel-2 ship counts for all areas over ``[start, end]`` (default: previous month)."""
    today = datetime.now(UTC).date()
    if start is None or end is None:
        prev_start, prev_end = previous_month_bounds(today)
        start_dt = prev_start if start is None else start
        end_dt = prev_end if end is None else end
    else:
        start_dt, end_dt = start, end

    target_areas = DEFAULT_AREAS if areas is None else tuple(areas)
    result = ShipsCaptureResult()

    for area in target_areas:
        existing = store.existing_obs_dates(SENTINEL2_SOURCE, area, SHIPS_VARIABLE, start=start_dt, end=end_dt)
        area_due = len(existing) == 0 if (start is None and end is None) else True
        if area_due:
            result.due = True
        try:
            rows = fetch_area_ships(area, start_dt, end_dt, http_get=http_get, read_fn=read_fn)
            inserted = store.add_observations(SENTINEL2_SOURCE, rows, backfill=backfill)
            result.rows += inserted
            result.areas_ok += 1
            logger.info(
                "Sentinel-2 %s (%s..%s): %d clear scenes, %d inserted", area, start_dt, end_dt, len(rows), inserted
            )
        except Exception as exc:
            result.failed.append(area)
            logger.exception("Sentinel-2 fetch failed for %s (%s..%s): %s", area, start_dt, end_dt, exc)

    return result
