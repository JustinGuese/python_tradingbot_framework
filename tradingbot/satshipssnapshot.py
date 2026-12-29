"""CronJob script: count Sentinel-2 ships for the previous calendar month.

Captures ``la_long_beach`` (signal), ``fujairah``, and ``hormuz`` (stored only)
into ``satellite_observations``. Exits 1 if nothing was written when data was due.
"""

from __future__ import annotations

import logging
import sys

from tradingbot.utils.config import setup_logging
from tradingbot.utils.db import init_db
from tradingbot.utils.satellite.sentinel import capture_ships

logger = logging.getLogger(__name__)


def main() -> int:
    setup_logging()
    init_db()
    result = capture_ships()
    logger.info(
        "satshipssnapshot: %d rows inserted, %d areas ok, due=%s, failed=%s",
        result.rows,
        result.areas_ok,
        result.due,
        result.failed,
    )
    if result.due and result.rows == 0:
        logger.error("satshipssnapshot wrote nothing while ship counts were due")
        return 1
    return 1 if (result.failed and result.areas_ok == 0) else 0


if __name__ == "__main__":
    sys.exit(main())
