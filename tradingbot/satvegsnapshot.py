"""CronJob script: refresh NOAA weekly vegetation greenness into ``satellite_observations``."""

from __future__ import annotations

import logging
import sys

from tradingbot.utils.config import setup_logging
from tradingbot.utils.db import init_db
from tradingbot.utils.satellite.vhi import capture_vegetation

logger = logging.getLogger(__name__)


def main() -> int:
    setup_logging()
    init_db()
    result = capture_vegetation()
    logger.info("satvegsnapshot: %d rows inserted, due=%s, failed=%s", result.rows, result.due, result.failed)
    if result.due and result.rows == 0:
        logger.error("satvegsnapshot wrote nothing while vegetation data was due")
        return 1
    return 1 if result.failed else 0


if __name__ == "__main__":
    sys.exit(main())
