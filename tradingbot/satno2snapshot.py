"""CronJob script: fetch Sentinel-5P ``COGT/NRTI`` NO2 excess for missing days of the last 5.

Stores daily ``no2_excess`` per fertilizer site in ``satellite_observations``.
Exits 1 if nothing was written when data was due.
"""

from __future__ import annotations

import logging
import sys

from tradingbot.utils.config import setup_logging
from tradingbot.utils.db import init_db
from tradingbot.utils.satellite.no2 import capture_no2

logger = logging.getLogger(__name__)


def main() -> int:
    setup_logging()
    init_db()
    result = capture_no2()
    logger.info(
        "satno2snapshot: %d rows inserted, %d site-days ok, due=%s, failed=%s",
        result.rows,
        result.site_days_ok,
        result.due,
        result.failed,
    )
    if result.due and result.rows == 0:
        logger.error("satno2snapshot wrote nothing while NO2 observations were due")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
