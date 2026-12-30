"""NOAA STAR weekly vegetation greenness (SMN, cropland) by state, averaged per crop belt."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

import requests

from tradingbot.utils.satellite import store
from tradingbot.utils.satellite.crops import VEG_SOURCE, VEG_STATES, VEG_VARIABLE

logger = logging.getLogger(__name__)

URL = "https://www.star.nesdis.noaa.gov/smcd/emb/vci/VH/get_TS_admin.php"
FIRST_YEAR = 1981
LINE_RE = re.compile(r"(\d{4}),\s*(\d{1,2}),\s*(-?[\d.]+),")


@dataclass
class VegCaptureResult:
    rows: int = 0
    due: bool = False
    failed: list[str] = field(default_factory=list)


def week_end(year: int, week: int) -> date:
    """Last day of NOAA week ``week``: weeks count in sevens from 1 January."""
    return date(year, 1, 1) + timedelta(days=7 * week - 1)


def parse_response(text: str) -> dict[date, float]:
    """``{week end: SMN}``; negative values are NOAA's missing code."""
    return {week_end(int(y), int(w)): float(v) for y, w, v in LINE_RE.findall(text) if float(v) >= 0 and int(w) <= 52}


def fetch_state(country: str, province: int, first_year: int, last_year: int) -> dict[date, float]:
    resp = requests.get(
        URL,
        params={"country": country, "provinceID": province, "year1": first_year, "year2": last_year, "type": "Mean"},
        headers={"User-Agent": "research-client/1.0"},
        timeout=120,
    )
    resp.raise_for_status()
    return parse_response(resp.text)


def capture_vegetation(
    *, start: date | None = None, end: date | None = None, backfill: bool = False
) -> VegCaptureResult:
    """Store every belt's weekly greenness (the mean of its states).

    Without ``start`` an empty belt is fetched from 1981 and a filled one from the
    previous year, so NOAA's re-smoothed recent weeks append as revisions.
    """
    today = datetime.now(UTC).date()
    end_dt = end or today
    result = VegCaptureResult()
    cache: dict[tuple[str, int, int], dict[date, float]] = {}
    for belt, states in VEG_STATES.items():
        latest = store.latest_obs_date(VEG_SOURCE, belt, VEG_VARIABLE)
        first = start.year if start else (FIRST_YEAR if latest is None else latest.year - 1)
        if latest is None or (today - latest).days > 21 or backfill:
            result.due = True
        try:
            series = []
            for country, province in states:
                key = (country, province, first)
                if key not in cache:
                    cache[key] = fetch_state(country, province, first, end_dt.year)
                if not cache[key]:
                    raise ValueError(f"no data for {country} province {province}")
                series.append(cache[key])
        except Exception:
            logger.exception("Vegetation fetch failed for %s", belt)
            result.failed.append(belt)
            continue
        weeks = set.intersection(*(set(s) for s in series))
        rows = [
            {"region": belt, "variable": VEG_VARIABLE, "obs_date": d, "value": sum(s[d] for s in series) / len(series)}
            for d in sorted(weeks)
            if d <= end_dt and (start is None or d >= start)
        ]
        result.rows += store.add_observations(VEG_SOURCE, rows, backfill=backfill)
    return result
