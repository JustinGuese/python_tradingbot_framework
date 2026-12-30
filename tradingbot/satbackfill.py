"""CLI backfill runner for satellite observations.

Usage:
    python -m tradingbot.satbackfill --source <power|gefs|sentinel2|s5p|vhi|eia> --from YYYY-MM-DD --to YYYY-MM-DD

Reuses the live fetchers with ``backfill=True`` so inserted rows receive
``arrival_date = obs_date + LAG_DAYS[source]``.
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date

from tradingbot.utils.config import setup_logging
from tradingbot.utils.db import init_db
from tradingbot.utils.satellite.crops import VEG_SOURCE
from tradingbot.utils.satellite.eia import capture_storage
from tradingbot.utils.satellite.gas_storage import EIA_SOURCE
from tradingbot.utils.satellite.gefs import capture_gefs
from tradingbot.utils.satellite.no2 import S5P_BACKFILL_KIND, S5P_LIVE_KIND, capture_no2
from tradingbot.utils.satellite.power import capture_weather
from tradingbot.utils.satellite.rules import GEFS_SOURCE, POWER_SOURCE, S5P_SOURCE, SENTINEL2_SOURCE
from tradingbot.utils.satellite.sentinel import capture_ships
from tradingbot.utils.satellite.vhi import capture_vegetation

logger = logging.getLogger(__name__)

SOURCES = (POWER_SOURCE, GEFS_SOURCE, SENTINEL2_SOURCE, S5P_SOURCE, VEG_SOURCE, EIA_SOURCE)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="satbackfill", description="Backfill satellite observations.")
    parser.add_argument("--source", required=True, choices=SOURCES, help="Observation source to backfill")
    parser.add_argument("--from", dest="start", required=True, help="Start date (YYYY-MM-DD)")
    parser.add_argument("--to", dest="end", required=True, help="End date (YYYY-MM-DD)")
    parser.add_argument("--regions", help="Comma-separated region/area/site subset (optional)")
    parser.add_argument(
        "--no2-kind",
        choices=(S5P_BACKFILL_KIND, S5P_LIVE_KIND),
        default=S5P_BACKFILL_KIND,
        help="S5P collection for s5p backfill (default: OFFL)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    start_dt = date.fromisoformat(args.start)
    end_dt = date.fromisoformat(args.end)
    if start_dt > end_dt:
        logger.error("Invalid date range: --from %s is after --to %s", start_dt, end_dt)
        return 1

    subset = [item.strip() for item in args.regions.split(",") if item.strip()] if args.regions else None

    setup_logging()
    init_db()

    if args.source == POWER_SOURCE:
        result = capture_weather(start=start_dt, end=end_dt, regions=subset, backfill=True)
    elif args.source == GEFS_SOURCE:
        result = capture_gefs(start=start_dt, end=end_dt, backfill=True)
    elif args.source == SENTINEL2_SOURCE:
        result = capture_ships(start=start_dt, end=end_dt, areas=subset, backfill=True)
    elif args.source == S5P_SOURCE:
        result = capture_no2(start=start_dt, end=end_dt, sites=subset, kind=args.no2_kind, backfill=True)
    elif args.source == VEG_SOURCE:
        result = capture_vegetation(start=start_dt, end=end_dt, backfill=True)
    elif args.source == EIA_SOURCE:
        result = capture_storage(start=start_dt, end=end_dt, backfill=True)
    else:
        raise ValueError(f"Unsupported source: {args.source!r}")

    logger.info(
        "satbackfill %s (%s..%s): %d rows inserted, due=%s, failed=%s",
        args.source,
        start_dt,
        end_dt,
        result.rows,
        result.due,
        result.failed,
    )
    if result.due and result.rows == 0:
        logger.error("satbackfill %s wrote nothing while data was due", args.source)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
