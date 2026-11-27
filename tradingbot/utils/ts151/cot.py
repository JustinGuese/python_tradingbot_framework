"""CFTC Commitments of Traders (COT) legacy futures ingestion (PLAN-ts151.md S2).

`refresh_cot` reads the legacy futures-only yearly zips on www.cftc.gov:
- `deacot1986_2016.zip` for 1986–2016;
- `deacot{YYYY}.zip` from 2017, with the current year's file updated every Friday.

The Public Reporting (Socrata) API `fetch_cot_records` serves the same data, but its host answers
403 to whole networks (verified 2026-11-27: www.cftc.gov 200, publicreporting.cftc.gov 403 from the
same IP). So it is not the job's source.
"""

from __future__ import annotations

import io
import json
import logging
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Sequence
from datetime import date, timedelta
from typing import Any

import pandas as pd

from tradingbot.utils.db import CotPosition, get_db_session
from tradingbot.utils.ts151.universes import COT_CODES

logger = logging.getLogger(__name__)

CFTC_COT_ENDPOINT = "https://publicreporting.cftc.gov/resource/6dca-aqww.json"

CFTC_ZIP_URL = "https://www.cftc.gov/files/dea/history/deacot{year}.zip"
CFTC_ZIP_LEGACY_YEARS = "1986_2016"  # one combined file covers 1986-2016

# Keywords accepted in the market name per code (any one must appear). CFTC renames contracts over
# time; every name below was seen in the files for that code:
#   067651  CRUDE OIL, LIGHT SWEET (to 2016)  ->  WTI-PHYSICAL (2026)
#   023651  NATURAL GAS                       ->  NAT GAS NYME
EXPECTED_COMMODITY_WORDS: dict[str, tuple[str, ...]] = {
    "067651": ("CRUDE", "WTI"),
    "023651": ("NATURAL GAS", "NAT GAS"),
    "088691": ("GOLD",),
    "084691": ("SILVER",),
    "085692": ("COPPER",),
    "002602": ("CORN",),
    "001602": ("WHEAT",),
    "005602": ("SOYBEANS",),
    "080732": ("SUGAR",),
}


def verify_cot_market_names(records: Sequence[dict[str, Any]]) -> None:
    """Verify that each code's market_name contains one of the expected commodity keywords.

    Raises ValueError on any mismatch.
    """
    for r in records:
        code = str(r.get("market_code", ""))
        expected = EXPECTED_COMMODITY_WORDS.get(code)
        if expected:
            mname = str(r.get("market_name", "")).upper()
            if not any(word in mname for word in expected):
                raise ValueError(f"CFTC market name mismatch for code {code}: expected one of {expected} in '{mname}'")


_ZIP_COLUMNS = {
    "Market and Exchange Names": "market_name",
    "As of Date in Form YYYY-MM-DD": "report_date",
    "CFTC Contract Market Code": "market_code",
    "Open Interest (All)": "open_interest",
    "Commercial Positions-Long (All)": "comm_long",
    "Commercial Positions-Short (All)": "comm_short",
    "Noncommercial Positions-Long (All)": "noncomm_long",
    "Noncommercial Positions-Short (All)": "noncomm_short",
    "Nonreportable Positions-Long (All)": "nonrep_long",
    "Nonreportable Positions-Short (All)": "nonrep_short",
}


def parse_cot_zip(content: bytes, market_codes: Sequence[str], start_date: date | None = None) -> list[dict[str, Any]]:
    """Parse one legacy futures-only COT zip (a single CSV inside) into position records."""
    with zipfile.ZipFile(io.BytesIO(content)) as zf:
        names = zf.namelist()
        if len(names) != 1:
            raise ValueError(f"expected one file in COT zip, found {names}")
        df = pd.read_csv(zf.open(names[0]), dtype={"CFTC Contract Market Code": str}, low_memory=False)
    df.columns = [c.strip() for c in df.columns]
    missing = [c for c in _ZIP_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(f"COT zip is missing columns {missing}")
    df = df[list(_ZIP_COLUMNS)].rename(columns=_ZIP_COLUMNS)
    df["market_code"] = df["market_code"].astype(str).str.strip()
    df = df[df["market_code"].isin(set(market_codes))]
    df["report_date"] = pd.to_datetime(df["report_date"]).dt.date
    if start_date is not None:
        df = df[df["report_date"] >= start_date]
    df["market_name"] = df["market_name"].astype(str).str.strip()
    for col in (
        "open_interest",
        "comm_long",
        "comm_short",
        "noncomm_long",
        "noncomm_short",
        "nonrep_long",
        "nonrep_short",
    ):
        df[col] = pd.to_numeric(df[col], errors="raise").astype(float)
    return df.to_dict("records")


def fetch_cot_records_zip(
    market_codes: Sequence[str],
    start_date: date,
    today: date | None = None,
    timeout: float = 120.0,
) -> list[dict[str, Any]]:
    """Fetch COT records for `market_codes` from `start_date` to today from the www.cftc.gov zips.

    Raises on any HTTP or parse failure (no partial history).
    """
    today = today or date.today()
    files: list[str] = []
    if start_date.year <= 2016:
        files.append(CFTC_ZIP_LEGACY_YEARS)
    files += [str(y) for y in range(max(start_date.year, 2017), today.year + 1)]

    records: list[dict[str, Any]] = []
    for name in files:
        url = CFTC_ZIP_URL.format(year=name)
        req = urllib.request.Request(url, headers={"User-Agent": "tradingbot-research"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            content = resp.read()
        records += parse_cot_zip(content, market_codes, start_date)
        logger.info("COT zip %s: %d rows so far", name, len(records))
    return records


def fetch_cot_records(
    market_codes: Sequence[str],
    start_date: date | None = None,
    endpoint: str = CFTC_COT_ENDPOINT,
    timeout: float = 30.0,
    page_size: int = 2000,
) -> list[dict[str, Any]]:
    """Fetch and parse COT records from the CFTC Public Reporting SODA API with pagination."""
    if not market_codes:
        return []

    codes_formatted = ", ".join(f"'{c}'" for c in market_codes)
    where_clause = f"cftc_contract_market_code in ({codes_formatted})"
    if start_date is not None:
        where_clause += f" and report_date_as_yyyy_mm_dd >= '{start_date.isoformat()}'"

    records: list[dict[str, Any]] = []
    offset = 0

    while True:
        params = {
            "$where": where_clause,
            "$order": "report_date_as_yyyy_mm_dd ASC, cftc_contract_market_code ASC",
            "$limit": str(page_size),
            "$offset": str(offset),
        }
        query_str = urllib.parse.urlencode(params)
        url = f"{endpoint}?{query_str}"

        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "tradingbot-research",
                "Accept": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            logger.error("Failed to fetch CFTC COT data from %s: %s", url, exc)
            raise

        if not isinstance(data, list) or not data:
            break

        for item in data:
            code = item.get("cftc_contract_market_code")
            dt_str = item.get("report_date_as_yyyy_mm_dd")
            if not code or not dt_str:
                continue

            try:
                rep_date = pd.to_datetime(dt_str).date()
                rec = {
                    "market_code": str(code),
                    "report_date": rep_date,
                    "market_name": str(item.get("market_and_exchange_names", "")),
                    "open_interest": float(item.get("open_interest_all", 0.0)),
                    "comm_long": float(item.get("comm_positions_long_all", 0.0)),
                    "comm_short": float(item.get("comm_positions_short_all", 0.0)),
                    "noncomm_long": float(item.get("noncomm_positions_long_all", 0.0)),
                    "noncomm_short": float(item.get("noncomm_positions_short_all", 0.0)),
                    "nonrep_long": float(item.get("nonrept_positions_long_all", 0.0)),
                    "nonrep_short": float(item.get("nonrept_positions_short_all", 0.0)),
                }
                records.append(rec)
            except Exception as e:
                logger.warning("Error parsing CFTC COT row %s: %s", item, e)
                continue

        if len(data) < page_size:
            break
        offset += page_size

    return records


def upsert_cot_positions(records: Sequence[dict[str, Any]], batch_size: int = 1000) -> int:
    """Idempotently upsert COT position records into ts151_cot_positions.

    Returns the count of records processed.
    """
    if not records:
        return 0

    total_upserted = 0
    with get_db_session() as session:
        dialect_name = session.bind.dialect.name if session.bind else "postgresql"

        for i in range(0, len(records), batch_size):
            chunk = records[i : i + batch_size]
            if dialect_name == "postgresql":
                from sqlalchemy.dialects.postgresql import insert as pg_insert

                stmt = pg_insert(CotPosition).values(chunk)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["market_code", "report_date"],
                    set_={
                        "market_name": stmt.excluded.market_name,
                        "open_interest": stmt.excluded.open_interest,
                        "comm_long": stmt.excluded.comm_long,
                        "comm_short": stmt.excluded.comm_short,
                        "noncomm_long": stmt.excluded.noncomm_long,
                        "noncomm_short": stmt.excluded.noncomm_short,
                        "nonrep_long": stmt.excluded.nonrep_long,
                        "nonrep_short": stmt.excluded.nonrep_short,
                    },
                )
                session.execute(stmt)
            elif dialect_name == "sqlite":
                from sqlalchemy.dialects.sqlite import insert as sqlite_insert

                stmt = sqlite_insert(CotPosition).values(chunk)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["market_code", "report_date"],
                    set_={
                        "market_name": stmt.excluded.market_name,
                        "open_interest": stmt.excluded.open_interest,
                        "comm_long": stmt.excluded.comm_long,
                        "comm_short": stmt.excluded.comm_short,
                        "noncomm_long": stmt.excluded.noncomm_long,
                        "noncomm_short": stmt.excluded.noncomm_short,
                        "nonrep_long": stmt.excluded.nonrep_long,
                        "nonrep_short": stmt.excluded.nonrep_short,
                    },
                )
                session.execute(stmt)
            else:
                for row in chunk:
                    existing = (
                        session.query(CotPosition)
                        .filter_by(
                            market_code=row["market_code"],
                            report_date=row["report_date"],
                        )
                        .first()
                    )
                    if existing is not None:
                        existing.market_name = row["market_name"]
                        existing.open_interest = row["open_interest"]
                        existing.comm_long = row["comm_long"]
                        existing.comm_short = row["comm_short"]
                        existing.noncomm_long = row["noncomm_long"]
                        existing.noncomm_short = row["noncomm_short"]
                        existing.nonrep_long = row["nonrep_long"]
                        existing.nonrep_short = row["nonrep_short"]
                    else:
                        session.add(CotPosition(**row))
            total_upserted += len(chunk)

    return total_upserted


def refresh_cot(
    codes: Sequence[str] | None = None,
    backfill: bool = False,
    days: int = 30,
    endpoint: str = CFTC_COT_ENDPOINT,
) -> int:
    """Refresh CFTC COT positions.

    If backfill is True, or if the table has no rows for any code, fetches full history
    back to 1986 (auto-backfill). Otherwise fetches the last `days` days.
    """
    target_codes = list(codes) if codes is not None else list(COT_CODES.values())

    # Check if any code has zero rows in the DB
    needs_backfill = backfill
    if not needs_backfill:
        with get_db_session() as session:
            for code in target_codes:
                count = session.query(CotPosition).filter_by(market_code=code).count()
                if count == 0:
                    logger.info("Market code %s has no existing rows; triggering auto-backfill from 1986", code)
                    needs_backfill = True
                    break

    start_date: date | None = None
    if needs_backfill:
        start_date = date(1986, 1, 1)
        logger.info("Running COT backfill from %s for codes: %s", start_date, target_codes)
    else:
        start_date = date.today() - timedelta(days=days)
        logger.info("Running incremental COT update from %s for codes: %s", start_date, target_codes)

    # endpoint is kept for API compatibility; the zips are the source (see module docstring).
    records = fetch_cot_records_zip(target_codes, start_date=start_date)
    logger.info("Fetched %d CFTC COT records", len(records))

    if records:
        verify_cot_market_names(records)
        upserted = upsert_cot_positions(records)
        logger.info("Successfully upserted %d COT position records", upserted)
        return upserted

    return 0
