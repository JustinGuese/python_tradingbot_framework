"""CronJob script: refresh NASA POWER daily weather observations into ``satellite_observations``.

Empty regions are fetched from 1981-01-01; populated regions are re-read from
``min_latest_date - overlap_days`` so revisions append as new ``arrival_date`` rows.
Exits 1 if nothing was written when data was due.
"""

from __future__ import annotations

import logging
import sys

from tradingbot.utils.config import setup_logging
from tradingbot.utils.db import init_db
from tradingbot.utils.satellite.power import capture_weather

logger = logging.getLogger(__name__)


def main() -> int:
    setup_logging()
    init_db()
    result = capture_weather()
    logger.info(
        "satweathersnapshot: %d rows inserted, %d regions ok, due=%s, failed=%s",
        result.rows,
        result.regions_ok,
        result.due,
        result.failed,
    )
    if result.due and result.rows == 0:
        logger.error("satweathersnapshot wrote nothing while weather data was due")
        return 1
    return 1 if (result.failed and result.regions_ok == 0) else 0


if __name__ == "__main__":
    sys.exit(main())
