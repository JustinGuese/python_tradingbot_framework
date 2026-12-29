"""CronJob script: record annual satellite crop forecasts and score completed outcomes.

Records the Spanish olive oil forecast once May is complete and yearly crop
direction forecasts for coffee, cocoa, cattle, and almonds. Scores any unscored
rows in ``signal_forecasts`` whose year appears in the bundled truth CSVs.
Exits 1 if nothing was recorded or scored when forecasts were due.
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date

from tradingbot.utils.config import setup_logging
from tradingbot.utils.db import init_db
from tradingbot.utils.satellite.forecasts import run_forecasts

logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Record and score annual satellite crop forecasts.")
    parser.add_argument("--as-of", dest="as_of", help="ISO date YYYY-MM-DD (default: today UTC)")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    as_of = date.fromisoformat(args.as_of) if args.as_of else None
    setup_logging()
    init_db()
    result = run_forecasts(as_of=as_of)
    logger.info(
        "satforecasts: recorded=%d scored=%d due=%d skipped=%d",
        result.recorded,
        result.scored,
        result.due,
        result.skipped,
    )
    if result.due > 0 and result.recorded == 0 and result.scored == 0:
        logger.error("satforecasts recorded and scored nothing while %d forecast(s) were due", result.due)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
