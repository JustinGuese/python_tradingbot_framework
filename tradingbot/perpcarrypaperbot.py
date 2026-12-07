"""
PerpCarryPaperBot: forward paper track of the equity-perp funding carry (long
the stock, short its Hyperliquid perp). Nothing is ordered anywhere.

Each run replays utils/perp_carry.simulate from PAPER_START over the stored
funding and candles, so it is idempotent and uses the backtest's own decisions.
The value written to the bot's row is NET OF THE T-BILL YIELD on the whole book,
so the weekly alphareport does not call plain cash yield an edge.

Study: docs/backtests/perp-carry-2026-12.md.
"""

import logging
from datetime import UTC, date, datetime, timedelta

from tradingbot.utils import perp_carry, perp_data
from tradingbot.utils.botclass import Bot

logger = logging.getLogger(__name__)

PAPER_START = date(2026, 12, 7)
PAPER_CAPITAL = 10_000.0
# The 14-day window won the walk-forward. 1.5x was picked AFTER seeing that 3x liquidates, so
# its backtest is not evidence: this forward record is the test.
PAPER_RULES = perp_carry.CarryRules(window_hours=336, leverage=1.5)
MAX_DATA_AGE = timedelta(hours=12)
# A replay over a half-backfilled universe records a book that never existed.
MIN_UNIVERSE_COVERAGE = 0.9


class PerpCarryPaperBot(Bot):
    def __init__(self):
        super().__init__("PerpCarryPaperBot", interval="1d", period="1y")

    def makeOneIteration(self) -> int:
        coins = list(perp_data.PERP_EQUITY_UNIVERSE)
        since = datetime.combine(PAPER_START, datetime.min.time()) - timedelta(days=30)
        funding = perp_data.load_funding(coins, since)
        candles = perp_data.load_candles(coins, since)
        newest = max((f.index.max() for f in funding.values()), default=None)
        now = datetime.now(UTC).replace(tzinfo=None)
        if newest is None or now - newest > MAX_DATA_AGE:
            raise RuntimeError(f"Perp funding is stale (newest {newest}): is perpsnapshot running?")

        loaded = [c for c in coins if c in funding and c in candles]
        warmup = datetime.combine(PAPER_START, datetime.min.time()) - timedelta(hours=PAPER_RULES.window_hours)
        covered = [
            c
            for c in loaded
            if all(d[c].index.min() <= warmup and now - d[c].index.max() <= MAX_DATA_AGE for d in (funding, candles))
        ]
        if len(covered) < MIN_UNIVERSE_COVERAGE * len(coins):
            raise RuntimeError(f"Only {len(covered)}/{len(coins)} perps have complete data: backfill unfinished?")
        dividends, splits = perp_data.stock_events(loaded, since)
        for coin in loaded:
            candles[coin], unmatched = perp_carry.split_adjust(candles[coin], splits[coin])
            if unmatched:
                logger.warning("%s split on %s has no matching perp price jump", coin, unmatched)

        result = perp_carry.simulate(
            funding,
            candles,
            perp_data.fetch_max_leverage(),
            dividends,
            perp_data.tbill_yield(since),
            PAPER_RULES,
            PAPER_START,
            now.date(),
            capital=PAPER_CAPITAL,
            close_at_end=False,
        )
        if result.daily.empty:
            logger.info("No decision day since %s yet", PAPER_START)
            return 0
        nav = float(result.daily["excess_nav"].iloc[-1])
        self._bot_repository.set_cash_nav(self.bot_name, nav)
        open_coins = sorted(p.coin for p in result.positions if p.exit is None)
        logger.info(
            "NAV over T-bills %.2f, money NAV %.2f, open: %s, liquidations: %d",
            nav,
            result.daily["nav"].iloc[-1],
            open_coins,
            len(result.liquidations),
        )
        return 0


if __name__ == "__main__":
    PerpCarryPaperBot().run()
