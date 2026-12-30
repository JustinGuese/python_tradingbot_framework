"""CronJob script: store the latest EIA weekly gas storage figure."""

from __future__ import annotations

import logging
import sys

from tradingbot.utils.config import setup_logging
from tradingbot.utils.db import init_db
from tradingbot.utils.satellite.eia import capture_storage

logger = logging.getLogger(__name__)


def main() -> int:
    setup_logging()
    init_db()
    result = capture_storage()
    logger.info("sateiasnapshot: %d rows inserted, due=%s, failed=%s", result.rows, result.due, result.failed)
    if result.due and result.rows == 0:
        logger.error("sateiasnapshot wrote nothing while a new storage report was due")
        return 1
    return 1 if result.failed else 0


if __name__ == "__main__":
    sys.exit(main())
