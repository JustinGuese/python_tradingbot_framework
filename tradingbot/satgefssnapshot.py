"""CronJob script: refresh missing NOAA GEFS Friday forecasts (last 4 weeks).

Stores ``wk1`` and ``wk2`` degree-day forecasts for ``cities_us`` in
``satellite_observations``. Exits 1 if nothing was written when data was due.
"""

from __future__ import annotations

import logging
import sys

from tradingbot.utils.config import setup_logging
from tradingbot.utils.db import init_db
from tradingbot.utils.satellite.gefs import capture_gefs

logger = logging.getLogger(__name__)


def main() -> int:
    setup_logging()
    init_db()
    result = capture_gefs()
    logger.info(
        "satgefssnapshot: %d rows inserted, %d Fridays ok, due=%s, failed=%s",
        result.rows,
        result.fridays_ok,
        result.due,
        result.failed,
    )
    if result.due and result.rows == 0:
        logger.error("satgefssnapshot wrote nothing while GEFS Fridays were due")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
