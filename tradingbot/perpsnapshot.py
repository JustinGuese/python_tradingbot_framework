"""
Not a bot: stores hourly funding and 1h/4h candles of the US-stock perps on
Hyperliquid's trade.xyz dex into perp_funding / perp_candles.

Runs every 6 hours, all week, because perps trade through weekends. The first
run backfills all funding history and can need more than one run to finish.
Exits 1 if every coin fails or the newest funding row is over 3 hours old.
"""

import logging
import sys
from datetime import UTC, datetime, timedelta

from tradingbot.utils.config import setup_logging
from tradingbot.utils.db import init_db
from tradingbot.utils.perp_data import PERP_EQUITY_UNIVERSE, capture, latest_funding_ts

logger = logging.getLogger(__name__)

MAX_AGE = timedelta(hours=3)


def main() -> int:
    setup_logging()
    init_db()
    done, failed, skipped = capture(list(PERP_EQUITY_UNIVERSE))
    logger.info("Perp capture: %d done, %d failed, %d left for the next run", len(done), len(failed), len(skipped))
    if failed:
        logger.warning("Failed coins: %s", ", ".join(failed))
    if not done:
        logger.error("No coin was captured")
        return 1
    newest = max(latest_funding_ts().values(), default=None)
    now = datetime.now(UTC).replace(tzinfo=None)
    if newest is None or now - newest > MAX_AGE:
        logger.error("Newest funding row is %s: stale", newest)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
