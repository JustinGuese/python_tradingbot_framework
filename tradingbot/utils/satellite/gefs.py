"""NOAA GEFS 2m temperature forecast fetcher (days 1-14 degree days).

Ported from ``scripts/onetime_satellite_ideas/fetch_gefs.py``:
- 2012-2019: GEFSv12 reforecast control member (``c00``)
- 2020-10 onward: operational ensemble mean (``geavg``)
- Days 1-14 at 06 + 18 UTC, averaged across ``WEATHER_REGIONS[GAS_WEATHER_REGION]``.

``eccodes`` is imported inside ``decode_grib_message`` only so non-satellite
imports never load it.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

import numpy as np
import requests

from tradingbot.utils.satellite import store
from tradingbot.utils.satellite.rules import (
    GAS_BASE_TEMP_C,
    GAS_GEFS_WK1_VAR,
    GAS_GEFS_WK2_VAR,
    GAS_WEATHER_REGION,
    GEFS_SOURCE,
    WEATHER_REGIONS,
)

logger = logging.getLogger(__name__)

CITIES: tuple[tuple[float, float], ...] = tuple(WEATHER_REGIONS[GAS_WEATHER_REGION])
STEPS: tuple[int, ...] = tuple(24 * d + h for d in range(1, 15) for h in (6, 18))
REFORECAST_BASE = "https://noaa-gefs-retrospective.s3.amazonaws.com/GEFSv12/reforecast"
OPERATIONAL_BASE = "https://noaa-gefs-pds.s3.amazonaws.com"
GEFS_ARCHIVE_GAP_START = date(2020, 1, 1)
GEFS_ARCHIVE_GAP_END = date(2020, 9, 30)
DEFAULT_LOOKBACK_WEEKS = 4
FRIDAY_WORKERS = 6  # each Friday already reads its lead times in parallel

HttpGet = Callable[..., Any]
DecodeFn = Callable[[bytes], float]


@dataclass
class GefsCaptureResult:
    """Summary of one GEFS capture run."""

    rows: int = 0
    due: bool = False
    fridays_ok: int = 0
    failed: list[str] = field(default_factory=list)


def _default_get(url: str, *, headers: dict[str, str] | None = None, timeout: int = 90) -> Any:
    for attempt in range(4):
        try:
            resp = requests.get(url, headers=headers, timeout=timeout)
            resp.raise_for_status()
            return resp
        except Exception:
            if attempt == 3:
                raise


def parse_idx(text: str) -> dict[int, str]:
    """Parse a GRIB2 ``.idx`` file into ``{lead_hour: 'bytes=start-end'}`` for 2m TMP."""
    lines = [line for line in text.strip().splitlines() if line.strip()]
    rows = [line.split(":") for line in lines]
    out: dict[int, str] = {}
    for i, r in enumerate(rows):
        if len(r) < 6:
            continue
        if r[3] == "TMP" and r[4] == "2 m above ground":
            start = r[1]
            end = str(int(rows[i + 1][1]) - 1) if i + 1 < len(rows) else ""
            token = r[5].split()[0]
            try:
                lead = int(token)
            except ValueError:
                continue
            out[lead] = f"bytes={start}-{end}"
    return out


def decode_grib_message(raw: bytes, points: Sequence[tuple[float, float]] = CITIES) -> float:
    """Decode a single GRIB2 2m temperature message and return mean Celsius at ``points``."""
    import eccodes

    g = eccodes.codes_new_from_message(raw)
    try:
        ni = eccodes.codes_get(g, "Ni")
        nj = eccodes.codes_get(g, "Nj")
        la0 = eccodes.codes_get(g, "latitudeOfFirstGridPointInDegrees")
        di = eccodes.codes_get(g, "iDirectionIncrementInDegrees")
        dj = eccodes.codes_get(g, "jDirectionIncrementInDegrees")
        values = eccodes.codes_get_values(g).reshape(nj, ni)
        temps = [values[round((la0 - la) / dj), round((lo % 360.0) / di)] for la, lo in points]
        return float(np.mean(temps)) - 273.15
    finally:
        eccodes.codes_release(g)


def compute_wk_degree_days(
    temps_c: Sequence[float],
    *,
    base_temp_c: float = GAS_BASE_TEMP_C,
) -> tuple[float, float]:
    """Convert 28 synoptic 2m temps (14 days x 2) into ``(wk1_dd, wk2_dd)``."""
    arr = np.asarray(temps_c, dtype=float)
    if arr.size != len(STEPS):
        raise ValueError(f"Expected {len(STEPS)} synoptic values, got {arr.size}")
    daily = arr.reshape(14, 2).mean(axis=1)
    dd = np.abs(daily - base_temp_c)
    return float(dd[:7].mean()), float(dd[7:].mean())


def _fetch_idx(url: str, http_get: HttpGet) -> dict[int, str]:
    resp = http_get(url + ".idx", timeout=90)
    return parse_idx(resp.text)


def build_gefs_urls(day: date, *, http_get: HttpGet | None = None) -> dict[int, tuple[str, str]]:
    """Build ``{lead_hour: (grib_url, range_header)}`` for an issue Friday."""
    getter = http_get or _default_get
    d = day.strftime("%Y%m%d")
    out: dict[int, tuple[str, str]] = {}
    if day.year <= 2019:
        long_span = "10-35" if day.weekday() == 2 else "10-16"
        files = [f"{REFORECAST_BASE}/{day.year}/{d}00/c00/Days:{p}/tmp_2m_{d}00_c00.grib2" for p in ("1-10", long_span)]
        for f in files:
            for h, rng in _fetch_idx(f, getter).items():
                if h in STEPS:
                    out.setdefault(h, (f, rng))
        return out

    def _one(h: int) -> tuple[int, tuple[str, str]]:
        f = f"{OPERATIONAL_BASE}/gefs.{d}/00/atmos/pgrb2ap5/geavg.t00z.pgrb2a.0p50.f{h:03d}"
        idx = _fetch_idx(f, getter)
        return h, (f, idx[h])

    if http_get is not None:
        return dict(_one(h) for h in STEPS)
    with ThreadPoolExecutor(max_workers=8) as ex:
        return dict(ex.map(_one, STEPS))


def fetch_friday(
    day: date,
    *,
    http_get: HttpGet | None = None,
    decode_fn: DecodeFn | None = None,
) -> tuple[float, float]:
    """Fetch GEFS days 1-14 for issue Friday ``day`` and return ``(wk1, wk2)`` degree days."""
    getter = http_get or _default_get
    decoder = decode_fn or decode_grib_message
    urls = build_gefs_urls(day, http_get=getter)
    missing_steps = [h for h in STEPS if h not in urls]
    if missing_steps:
        raise ValueError(f"GEFS {day}: missing lead hours {missing_steps[:5]}")

    def _one(h: int) -> float:
        f, rng = urls[h]
        resp = getter(f, headers={"Range": rng}, timeout=90)
        return decoder(resp.content)

    if http_get is not None or decode_fn is not None:
        temps = [_one(h) for h in STEPS]
    else:
        with ThreadPoolExecutor(max_workers=8) as ex:
            temps = list(ex.map(_one, STEPS))
    return compute_wk_degree_days(temps)


def fridays_in_range(start: date, end: date, *, skip_archive_gap: bool = True) -> list[date]:
    """Return all Fridays in ``[start, end]``, optionally skipping the 2020-01..2020-09 GEFS gap."""
    if start > end:
        return []
    offset = (4 - start.weekday()) % 7
    cur = start + timedelta(days=offset)
    out: list[date] = []
    while cur <= end:
        if not (skip_archive_gap and GEFS_ARCHIVE_GAP_START <= cur <= GEFS_ARCHIVE_GAP_END):
            out.append(cur)
        cur += timedelta(days=7)
    return out


def missing_fridays(start: date, end: date, existing: set[date]) -> list[date]:
    """Return Fridays in ``[start, end]`` absent from ``existing``."""
    return [d for d in fridays_in_range(start, end) if d not in existing]


def capture_gefs(
    *,
    start: date | None = None,
    end: date | None = None,
    backfill: bool = False,
    lookback_weeks: int = DEFAULT_LOOKBACK_WEEKS,
    http_get: HttpGet | None = None,
    decode_fn: DecodeFn | None = None,
) -> GefsCaptureResult:
    """Fetch missing Fridays of GEFS forecasts and store ``wk1`` and ``wk2`` observations."""
    today = datetime.now(UTC).date()
    end_dt = today if end is None else end
    start_dt = end_dt - timedelta(weeks=lookback_weeks) if start is None else start
    due_cutoff = end_dt - timedelta(days=store.LAG_DAYS[GEFS_SOURCE])

    have_wk1 = store.existing_obs_dates(GEFS_SOURCE, GAS_WEATHER_REGION, GAS_GEFS_WK1_VAR, start=start_dt, end=end_dt)
    have_wk2 = store.existing_obs_dates(GEFS_SOURCE, GAS_WEATHER_REGION, GAS_GEFS_WK2_VAR, start=start_dt, end=end_dt)
    have_both = have_wk1 & have_wk2
    todo = missing_fridays(start_dt, end_dt, have_both)

    result = GefsCaptureResult(due=any(d <= due_cutoff for d in todo) if start is None else bool(todo))

    def _one(day: date) -> tuple[date, tuple[float, float] | None]:
        try:
            return day, fetch_friday(day, http_get=http_get, decode_fn=decode_fn)
        except Exception as exc:
            logger.warning("GEFS fetch failed for %s: %s", day, exc)
            return day, None

    # Saved a few weeks at a time, so a long backfill that dies keeps what it already read.
    with ThreadPoolExecutor(max_workers=FRIDAY_WORKERS) as ex:
        for i in range(0, len(todo), FRIDAY_WORKERS):
            for day, value in ex.map(_one, todo[i : i + FRIDAY_WORKERS]):
                if value is None:
                    result.failed.append(day.isoformat())
                    continue
                wk1, wk2 = value
                rows = [
                    {"region": GAS_WEATHER_REGION, "variable": GAS_GEFS_WK1_VAR, "obs_date": day, "value": wk1},
                    {"region": GAS_WEATHER_REGION, "variable": GAS_GEFS_WK2_VAR, "obs_date": day, "value": wk2},
                ]
                inserted = store.add_observations(GEFS_SOURCE, rows, backfill=backfill)
                result.rows += inserted
                result.fridays_ok += 1
                logger.info("GEFS %s: wk1=%.2f wk2=%.2f (%d inserted)", day, wk1, wk2, inserted)

    return result
