"""NASA POWER daily point API fetcher for satellite weather regions.

Fetches daily point values from NASA POWER (AG community), computes the mean
across each region's coordinate list from ``rules.WEATHER_REGIONS``, and stores
observations via ``tradingbot.utils.satellite.store``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

import numpy as np
import requests

from tradingbot.utils.satellite import store
from tradingbot.utils.satellite.rules import POWER_SOURCE, WEATHER_REGIONS, WEATHER_VARS

logger = logging.getLogger(__name__)

POWER_API_URL = "https://power.larc.nasa.gov/api/temporal/daily/point"
POWER_DEFAULT_START = date(1981, 1, 1)
POWER_DEFAULT_OVERLAP_DAYS = 10
_FILL_THRESHOLD = -900.0

HttpGet = Callable[..., Any]


@dataclass
class WeatherCaptureResult:
    """Summary of one NASA POWER capture run."""

    rows: int = 0
    due: bool = False
    regions_ok: int = 0
    failed: list[str] = field(default_factory=list)


def _default_get(url: str, *, params: dict[str, str] | None = None, timeout: int = 120) -> Any:
    for attempt in range(3):
        try:
            resp = requests.get(url, params=params, timeout=timeout)
            resp.raise_for_status()
            return resp
        except Exception:
            if attempt == 2:
                raise


def parse_power_response(
    payload: Mapping[str, Any],
    variables: Sequence[str] = WEATHER_VARS,
) -> dict[str, dict[date, float]]:
    """Parse one NASA POWER daily point JSON response into ``{var: {date: value}}``."""
    header = payload.get("header") or {}
    fill_raw = header.get("fill_value", -999.0)
    try:
        fill_value = float(fill_raw)
    except (TypeError, ValueError):
        fill_value = -999.0

    params = (payload.get("properties") or {}).get("parameter") or {}
    out: dict[str, dict[date, float]] = {}
    for var in variables:
        raw_series = params.get(var) or {}
        cleaned: dict[date, float] = {}
        for day_key, raw_val in raw_series.items():
            if raw_val is None:
                continue
            try:
                val = float(raw_val)
            except (TypeError, ValueError):
                continue
            if not np.isfinite(val) or val == fill_value or val <= _FILL_THRESHOLD:
                continue
            try:
                obs_dt = date(int(day_key[:4]), int(day_key[4:6]), int(day_key[6:8]))
            except (TypeError, ValueError):
                continue
            cleaned[obs_dt] = val
        out[var] = cleaned
    return out


def aggregate_point_series(
    point_results: Sequence[Mapping[str, Mapping[date, float]]],
    variables: Sequence[str] = WEATHER_VARS,
) -> dict[str, dict[date, float]]:
    """Compute the mean across region points per ``(variable, obs_date)``."""
    out: dict[str, dict[date, float]] = {}
    for var in variables:
        buckets: dict[date, list[float]] = {}
        for pt in point_results:
            for obs_dt, val in pt.get(var, {}).items():
                if val is not None and np.isfinite(val):
                    buckets.setdefault(obs_dt, []).append(float(val))
        out[var] = {obs_dt: float(np.mean(vals)) for obs_dt, vals in sorted(buckets.items()) if vals}
    return out


def fetch_point(
    lat: float,
    lon: float,
    start: date,
    end: date,
    *,
    variables: Sequence[str] = WEATHER_VARS,
    http_get: HttpGet | None = None,
) -> dict[str, dict[date, float]]:
    """Fetch and parse daily POWER data for a single ``(lat, lon)`` coordinate."""
    getter = http_get or _default_get
    params = {
        "parameters": ",".join(variables),
        "community": "AG",
        "longitude": f"{lon:.4f}",
        "latitude": f"{lat:.4f}",
        "start": start.strftime("%Y%m%d"),
        "end": end.strftime("%Y%m%d"),
        "format": "JSON",
    }
    resp = getter(POWER_API_URL, params=params, timeout=120)
    payload = resp.json() if hasattr(resp, "json") else resp
    return parse_power_response(payload, variables=variables)


def fetch_region(
    region: str,
    start: date,
    end: date,
    *,
    variables: Sequence[str] = WEATHER_VARS,
    points: Sequence[tuple[float, float]] | None = None,
    http_get: HttpGet | None = None,
) -> list[dict[str, Any]]:
    """Fetch daily point series for ``region`` and return mean observation rows."""
    coords = WEATHER_REGIONS[region] if points is None else points
    point_results = [
        fetch_point(lat, lon, start, end, variables=variables, http_get=http_get)
        for lat, lon in coords
    ]
    aggregated = aggregate_point_series(point_results, variables=variables)
    rows: list[dict[str, Any]] = []
    for var in variables:
        for obs_dt, val in aggregated.get(var, {}).items():
            rows.append(
                {
                    "region": region,
                    "variable": var,
                    "obs_date": obs_dt,
                    "value": val,
                }
            )
    return rows


def capture_weather(
    *,
    start: date | None = None,
    end: date | None = None,
    regions: Sequence[str] | None = None,
    variables: Sequence[str] = WEATHER_VARS,
    backfill: bool = False,
    overlap_days: int = POWER_DEFAULT_OVERLAP_DAYS,
    http_get: HttpGet | None = None,
) -> WeatherCaptureResult:
    """Fetch and persist NASA POWER daily observations for all (or selected) regions.

    When ``start`` is omitted, any region missing data for any requested variable
    is fetched from ``POWER_DEFAULT_START`` (1981-01-01); populated regions are
    re-read from ``min_latest_date - overlap_days`` so revisions are captured.
    """
    today = datetime.now(UTC).date()
    end_dt = today if end is None else end
    due_cutoff = end_dt - timedelta(days=store.LAG_DAYS[POWER_SOURCE])
    target_regions = tuple(WEATHER_REGIONS.keys()) if regions is None else tuple(regions)

    result = WeatherCaptureResult()
    for region in target_regions:
        if start is not None:
            reg_start = start
            region_due = reg_start <= end_dt
        else:
            latests = [store.latest_obs_date(POWER_SOURCE, region, var) for var in variables]
            if any(dt_val is None for dt_val in latests):
                reg_start = POWER_DEFAULT_START
                region_due = True
            else:
                min_latest = min(dt_val for dt_val in latests if dt_val is not None)
                reg_start = max(POWER_DEFAULT_START, min_latest - timedelta(days=overlap_days))
                region_due = min_latest < due_cutoff

        if region_due:
            result.due = True
        if reg_start > end_dt:
            continue

        try:
            rows = fetch_region(region, reg_start, end_dt, variables=variables, http_get=http_get)
            inserted = store.add_observations(POWER_SOURCE, rows, backfill=backfill)
            result.rows += inserted
            result.regions_ok += 1
            logger.info(
                "POWER %s (%s..%s): %d candidate rows, %d inserted",
                region,
                reg_start,
                end_dt,
                len(rows),
                inserted,
            )
        except Exception as exc:
            result.failed.append(region)
            logger.exception("POWER fetch failed for %s (%s..%s): %s", region, reg_start, end_dt, exc)

    return result
