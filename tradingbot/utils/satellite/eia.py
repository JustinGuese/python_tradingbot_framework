"""EIA weekly working gas in underground storage (lower 48), no API key.

The history file (``.xls``) is for the backfill; the live report JSON carries the
current and previous week. History may contain later revisions.
"""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass, field
from datetime import date

import pandas as pd
import requests

from tradingbot.utils.satellite import store
from tradingbot.utils.satellite.gas_storage import EIA_REGION, EIA_SOURCE, EIA_VARIABLE

logger = logging.getLogger(__name__)

HISTORY_URL = "https://ir.eia.gov/ngs/ngshistory.xls"
REPORT_URL = "https://ir.eia.gov/ngs/wngsr.json"
HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) research-client/1.0"}
STALE_DAYS = 14  # a week ending this long ago should have been followed by another


@dataclass
class StorageCaptureResult:
    rows: int = 0
    due: bool = False
    failed: list[str] = field(default_factory=list)


def _get(url: str) -> bytes:
    resp = requests.get(url, headers=HEADERS, timeout=60)
    resp.raise_for_status()
    return resp.content


def _row(week: date, value: float) -> dict:
    return {"region": EIA_REGION, "variable": EIA_VARIABLE, "obs_date": week, "value": float(value)}


def parse_report(content: bytes) -> list[dict]:
    """Current and previous week's total from the weekly report JSON."""
    payload = pd.read_json(io.StringIO(content.decode("utf-8-sig")), typ="series")
    total = next(s for s in payload["series"] if "total lower 48" in s["name"].lower())
    newest = date.fromisoformat(payload["current_week"])
    return [
        _row(date.fromisoformat(week), value)
        for week, value in total["data"]
        if (newest - date.fromisoformat(week)).days <= 7 and value is not None
    ]


def parse_history(content: bytes) -> list[dict]:
    """Every week in the history workbook (needs ``xlrd``)."""
    sheet = pd.read_excel(io.BytesIO(content), header=None)
    header = next(i for i, row in sheet.iterrows() if "Week ending" in [str(v).strip() for v in row])
    names = [str(v).strip() for v in sheet.iloc[header]]
    total = next(i for i, n in enumerate(names) if n.lower().startswith("total lower 48"))
    week = names.index("Week ending")
    body = sheet.iloc[header + 1 :, [week, total]].dropna()
    return [_row(pd.Timestamp(d).date(), v) for d, v in body.itertuples(index=False)]


def capture_storage(
    *, start: date | None = None, end: date | None = None, backfill: bool = False
) -> StorageCaptureResult:
    """Store the latest report, or the history between ``start`` and ``end`` when backfilling."""
    result = StorageCaptureResult()
    latest = store.latest_obs_date(EIA_SOURCE, EIA_REGION, EIA_VARIABLE)
    result.due = backfill or latest is None or (date.today() - latest).days >= STALE_DAYS
    try:
        rows = parse_history(_get(HISTORY_URL)) if backfill else parse_report(_get(REPORT_URL))
    except Exception:
        logger.exception("EIA storage fetch failed")
        result.failed.append(EIA_REGION)
        return result
    rows = [r for r in rows if (start is None or r["obs_date"] >= start) and (end is None or r["obs_date"] <= end)]
    result.rows = store.add_observations(EIA_SOURCE, rows, backfill=backfill)
    return result
