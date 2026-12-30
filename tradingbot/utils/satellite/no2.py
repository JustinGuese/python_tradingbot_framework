"""Sentinel-5P tropospheric NO2 excess fetcher for fertilizer plants.

Ported from ``scripts/onetime_satellite_outages/fetch_no2.py``, using
``COGT/NRTI`` preliminary files by default for live runs. Because NRTI granules
are short pieces, S3 listings are paginated via ``ContinuationToken`` and
neighbouring pieces around the estimated overpass time are tried until one
covers the site with enough valid pixels.

``rasterio`` is imported inside ``read_no2_window`` only.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import requests

from tradingbot.utils.satellite import store
from tradingbot.utils.satellite.rules import OUTAGE_NO2_VARIABLE, OUTAGE_SITES, S5P_SOURCE

logger = logging.getLogger(__name__)

S5P_BUCKET_URL = "https://meeo-s5p.s3.amazonaws.com"
S5P_LIVE_KIND = "NRTI"
S5P_BACKFILL_KIND = "OFFL"
NO2_KEY_SUFFIX = "_PRODUCT_nitrogendioxide_tropospheric_column_4326.tif"
NO2_TIME_RE = re.compile(r"NO2____(\d{8}T\d{6})_(\d{8}T\d{6})")
NO2_RADIUS_DEG = 0.6
NO2_CORE_RADIUS_DEG = 0.12
NO2_RING_INNER_DEG = 0.3
NO2_RING_OUTER_DEG = 0.6
NO2_MIN_CORE_VALID = 0.5
NO2_MIN_RING_VALID = 0.3
NO2_MAX_DELTA_HOURS = 2.0  # one orbit either side
NO2_NEIGHBOUR_LIMIT = 48  # 5-minute NRTI pieces: cover the whole NO2_MAX_DELTA_HOURS window
DEFAULT_LOOKBACK_DAYS = 5
NO2_WORKERS = 24  # a remote read is almost all waiting

HttpGet = Callable[..., Any]
No2ReadFn = Callable[[str, float, float, float], tuple[np.ndarray, float | None]]


@dataclass
class No2CaptureResult:
    """Summary of one Sentinel-5P NO2 capture run.

    ``due`` means new rows should have been written: in a live run, the newest
    reading of any site is older than the publication lag or a listing failed.
    Cloudy site-days stay missing for good and do not make a run due.
    """

    rows: int = 0
    due: bool = False
    site_days_ok: int = 0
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


def parse_s3_list_xml(xml_text: str, *, suffix: str = NO2_KEY_SUFFIX) -> tuple[list[str], str | None]:
    """Parse an S3 ListObjectsV2 XML page, returning ``(matching_keys, next_continuation_token)``."""
    root = ET.fromstring(xml_text)
    keys: list[str] = []
    truncated = False
    next_token: str | None = None
    for elem in root.iter():
        tag = _local_tag(elem.tag)
        if tag == "Key" and elem.text and elem.text.endswith(suffix):
            keys.append(elem.text)
        elif tag == "IsTruncated" and elem.text:
            truncated = elem.text.strip().lower() == "true"
        elif tag == "NextContinuationToken" and elem.text:
            next_token = elem.text.strip()
    return keys, (next_token if truncated and next_token else None)


def list_no2_keys(
    day: dt.date,
    *,
    kind: str = S5P_LIVE_KIND,
    http_get: HttpGet | None = None,
) -> list[str]:
    """List all NO2 GeoTIFF keys for ``day`` across all S3 pagination pages."""
    getter = http_get or _default_get
    prefix = f"COGT/{kind}/L2__NO2___/{day:%Y/%m/%d}/"
    keys: list[str] = []
    token: str | None = None
    seen_tokens: set[str] = set()
    while True:
        params = {"list-type": "2", "prefix": prefix}
        if token:
            params["continuation-token"] = token
        resp = getter(f"{S5P_BUCKET_URL}/", params=params, timeout=60)
        page_keys, next_token = parse_s3_list_xml(resp.text)
        keys.extend(page_keys)
        if not next_token or next_token in seen_tokens:
            break
        seen_tokens.add(next_token)
        token = next_token
    return keys


def estimated_overpass_utc(day: dt.date, lon: float) -> dt.datetime:
    """Estimated Sentinel-5P sun-synchronous overpass (~13:30 local solar time) in UTC."""
    return dt.datetime.combine(day, dt.time()) + dt.timedelta(hours=13.5 - lon / 15.0)


def rank_overpass_keys(
    keys: Sequence[str],
    target_time: dt.datetime,
    *,
    max_delta_hours: float = NO2_MAX_DELTA_HOURS,
    limit: int = NO2_NEIGHBOUR_LIMIT,
) -> list[str]:
    """Order granule keys around ``target_time``: containing pieces first, then nearest neighbours."""
    max_delta_s = max_delta_hours * 3600.0
    scored: list[tuple[int, float, str]] = []
    for k in keys:
        m = NO2_TIME_RE.search(k)
        if not m:
            continue
        start_dt = dt.datetime.strptime(m.group(1), "%Y%m%dT%H%M%S")
        end_dt = dt.datetime.strptime(m.group(2), "%Y%m%dT%H%M%S")
        if start_dt <= target_time <= end_dt:
            scored.append((0, 0.0, k))
        else:
            dist = min(abs((start_dt - target_time).total_seconds()), abs((end_dt - target_time).total_seconds()))
            if dist <= max_delta_s:
                scored.append((1, dist, k))
    scored.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item[2] for item in scored[:limit]]


def read_no2_window(
    url: str, lat: float, lon: float, radius: float = NO2_RADIUS_DEG
) -> tuple[np.ndarray, float | None]:
    """Read a lat/lon window from an S5P GeoTIFF using rasterio."""
    import rasterio
    from rasterio.windows import from_bounds

    # Without these GDAL probes for sidecar files on every open (4 s instead of 2 s).
    env = rasterio.Env(
        GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
        CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif",
        GDAL_HTTP_TIMEOUT=60,  # the default is to wait forever
        GDAL_HTTP_MAX_RETRY=2,
    )
    with env, rasterio.open(url) as dataset:
        win = from_bounds(lon - radius, lat - radius, lon + radius, lat + radius, dataset.transform)
        arr = dataset.read(1, window=win, boundless=True, fill_value=np.nan, masked=False).astype(float)
        return arr, dataset.nodata


def compute_no2_excess(
    no2: np.ndarray,
    qa: np.ndarray,
    nodata: float | None = None,
) -> float | None:
    """Compute core-minus-ring NO2 excess matching PR #4 ``fetch_no2.py``."""
    a = np.array(no2, dtype=float, copy=True)
    if a.size == 0 or a.ndim != 2 or a.shape[0] == 0 or a.shape[1] == 0:
        return None
    if nodata is not None:
        a[a == nodata] = np.nan
    a[np.abs(a) > 1.0] = np.nan

    q = np.asarray(qa, dtype=float)
    qmax = float(np.nanmax(q)) if np.isfinite(q).any() else 0.0
    threshold = 0.75 if qmax <= 1.5 else 75.0
    a[~(q >= threshold)] = np.nan

    h, w = a.shape
    yy, xx = np.mgrid[0:h, 0:w]
    span = 2.0 * NO2_RADIUS_DEG
    r = np.hypot((yy + 0.5) / h * span - NO2_RADIUS_DEG, (xx + 0.5) / w * span - NO2_RADIUS_DEG)
    core = a[r < NO2_CORE_RADIUS_DEG]
    ring = a[(r > NO2_RING_INNER_DEG) & (r < NO2_RING_OUTER_DEG)]
    if core.size == 0 or ring.size == 0:
        return None
    if float(np.isfinite(core).mean()) < NO2_MIN_CORE_VALID:
        return None
    if float(np.isfinite(ring).mean()) < NO2_MIN_RING_VALID:
        return None
    val = float(np.nanmean(core) - np.nanmedian(ring))
    return val if np.isfinite(val) else None


def fetch_site_day(
    site: str,
    lat: float,
    lon: float,
    day: dt.date,
    keys: Sequence[str],
    *,
    read_fn: No2ReadFn | None = None,
) -> float | None:
    """Try candidate pieces around the estimated overpass until one covers ``site``."""
    reader = read_fn or read_no2_window
    target_time = estimated_overpass_utc(day, lon)
    candidates = rank_overpass_keys(keys, target_time)
    errors: list[Exception] = []
    for k in candidates:
        try:
            no2_arr, nodata = reader(f"{S5P_BUCKET_URL}/{k}", lat, lon, NO2_RADIUS_DEG)
            # Most neighbouring pieces do not reach the site; do not fetch their quality band.
            if not (np.isfinite(no2_arr) & (no2_arr != nodata) & (np.abs(no2_arr) <= 1.0)).any():
                continue
            qa_key = k.replace("nitrogendioxide_tropospheric_column", "qa_value")
            qa_arr, _ = reader(f"{S5P_BUCKET_URL}/{qa_key}", lat, lon, NO2_RADIUS_DEG)
            val = compute_no2_excess(no2_arr, qa_arr, nodata=nodata)
            if val is not None:
                return val
        except Exception as exc:
            errors.append(exc)
            continue
    # A broken reader would otherwise look exactly like a cloudy day.
    if errors:
        logger.warning(
            "S5P %s %s: %d of %d pieces failed to read, last: %r",
            site,
            day,
            len(errors),
            len(candidates),
            errors[-1],
        )
    return None


def capture_no2(
    *,
    start: dt.date | None = None,
    end: dt.date | None = None,
    sites: Sequence[str] | None = None,
    kind: str = S5P_LIVE_KIND,
    backfill: bool = False,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    http_get: HttpGet | None = None,
    read_fn: No2ReadFn | None = None,
) -> No2CaptureResult:
    """Fetch missing NO2 excess site-days (default: last 5 days, ``COGT/NRTI``)."""
    today = dt.datetime.now(dt.UTC).date()
    end_dt = today if end is None else end
    start_dt = end_dt - dt.timedelta(days=lookback_days) if start is None else start
    due_cutoff = end_dt - dt.timedelta(days=store.LAG_DAYS[S5P_SOURCE])

    target_sites = tuple(OUTAGE_SITES.keys()) if sites is None else tuple(sites)
    missing_by_day: dict[dt.date, list[str]] = {}
    fresh = False  # some site already has a reading as recent as the lag allows
    for site in target_sites:
        have = store.existing_obs_dates(S5P_SOURCE, site, OUTAGE_NO2_VARIABLE, start=start_dt, end=end_dt)
        fresh = fresh or any(d >= due_cutoff for d in have)
        cur = start_dt
        while cur <= end_dt:
            if cur not in have:
                missing_by_day.setdefault(cur, []).append(site)
            cur += dt.timedelta(days=1)

    result = No2CaptureResult(due=bool(missing_by_day) and (start is not None or not fresh))

    def _list(day: dt.date) -> tuple[dt.date, list[str] | None]:
        try:
            return day, list_no2_keys(day, kind=kind, http_get=http_get)
        except Exception as exc:
            logger.warning("S5P listing failed for %s (%s): %s", day, kind, exc)
            return day, None

    def _value(job: tuple[dt.date, str, list[str]]) -> dict[str, Any] | None:
        day, site, keys = job
        val = fetch_site_day(site, *OUTAGE_SITES[site], day, keys, read_fn=read_fn)
        if val is None:
            return None
        return {"region": site, "variable": OUTAGE_NO2_VARIABLE, "obs_date": day, "value": val}

    # Saved month by month, so a long backfill that dies keeps what it already read.
    months: dict[tuple[int, int], list[dt.date]] = {}
    for day in sorted(missing_by_day):
        months.setdefault((day.year, day.month), []).append(day)

    with ThreadPoolExecutor(max_workers=NO2_WORKERS) as ex:
        for days in months.values():
            jobs: list[tuple[dt.date, str, list[str]]] = []
            for day, keys in ex.map(_list, days):
                if keys is None:
                    result.failed.append(day.isoformat())
                elif not keys:
                    logger.info("S5P %s (%s): no granules listed", day, kind)
                else:
                    jobs.extend((day, site, keys) for site in missing_by_day[day])
            rows = [row for row in ex.map(_value, jobs) if row is not None]
            result.site_days_ok += len(rows)
            if rows:
                result.rows += store.add_observations(S5P_SOURCE, rows, backfill=backfill)
                logger.info(
                    "S5P through %s: %d site-days, %d rows inserted", days[-1], result.site_days_ok, result.rows
                )

    result.due = result.due or bool(result.failed)
    logger.info(
        "S5P %s (%s..%s): %d site-days fetched, %d inserted", kind, start_dt, end_dt, result.site_days_ok, result.rows
    )
    return result
