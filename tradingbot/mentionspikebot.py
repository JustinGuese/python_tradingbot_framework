"""
Mention Spike Bot (example, live data only, not backtestable)

A Level 2 bot: once a day it asks the AssetFeed API how many posts mentioned
each ticker, buys a small slice when talk jumps and the mood is good, and sells
again a few days later.

Rules, per ticker:
  - Look at the latest weekday in the window of mention counts (7 days, or
    ASSETFEED_DAYS).
  - "Talk jumped": that day is at least SPIKE_RATIO times the median of the
    earlier weekdays. Weekends are left out, because stock talk drops sharply
    then. Days without a value are left out too, never counted as zero.
  - "Mood is good": the AssetFeed index for that same day (0 = very bearish,
    100 = very bullish) is at least MIN_MOOD.
  - Sell HOLD_DAYS calendar days after the last buy.

The data arrives late, so the newest day can be the day before yesterday.

Needs ASSETFEED_API_KEY in the environment. ASSETFEED_DAYS (3, 7, 14, 30, 90,
180 or 365) changes the window, if the key includes that range. API reference:
https://assetfeed.com/market-data/api?utm_source=github&utm_medium=pr&utm_campaign=integrations&utm_content=python_tradingbot_framework

Nothing here is a trading signal or advice. The thresholds are picked by hand
and have not been tested against history.

Run once with: python -m tradingbot.mentionspikebot
"""

import logging
import os
from datetime import UTC, date, datetime, timedelta
from statistics import median

import httpx

from tradingbot.utils.botclass import Bot
from tradingbot.utils.db import Trade, get_db_session
from tradingbot.utils.runner import run_bot

logger = logging.getLogger(__name__)

API_URL = "https://api.assetfeed.com/api/v2/get_chart_data"
TICKERS = ["AAPL", "NVDA", "TSLA"]
DAYS = 7  # default window; ASSETFEED_DAYS overrides it
ALLOWED_DAYS = (3, 7, 14, 30, 90, 180, 365)
SPIKE_RATIO = 2.0  # latest weekday vs median of the earlier weekdays
MIN_EARLIER_WEEKDAYS = 3  # fewer than this and there is nothing to compare with
MIN_MOOD = 55  # AssetFeed index, 0-100
MAX_DATA_AGE_DAYS = 4  # don't act on a day older than this
POSITION_SIZE_PCT = 0.1  # spend 10% of available cash per buy
HOLD_DAYS = 5


class KeyRefused(RuntimeError):
    """The key cannot be used for the rest of this run."""


def history_days() -> int:
    raw = os.environ.get("ASSETFEED_DAYS", "").strip()
    if not raw:
        return DAYS
    if raw.isdigit() and int(raw) in ALLOWED_DAYS:
        return int(raw)
    logger.warning("ASSETFEED_DAYS=%s is not one of %s, using %s", raw, ALLOWED_DAYS, DAYS)
    return DAYS


def refusal_reason(response: httpx.Response) -> str | None:
    """Plain words for a refused or used-up key, None for any other reply."""
    if response.status_code == 401:
        return "the API key was not accepted, check ASSETFEED_API_KEY (HTTP 401)"
    if response.status_code == 429:
        return "this key has no requests left for now, try again later (HTTP 429)"
    if response.status_code != 403:
        return None
    try:
        code = response.json()["error"]["code"]
    except (KeyError, TypeError, ValueError):
        code = None
    if code == "tier_restricted":
        return "this key does not include that many days, set ASSETFEED_DAYS to 7 or fewer (HTTP 403)"
    return "access was refused for this key (HTTP 403)"


def fetch_series(ticker: str, kind: str, api_key: str) -> dict[date, float]:
    """
    Daily values for one stock, as {day: value}.

    kind is "mentions" or "index". Days the API reports as null are not in the
    result: they are days with too few posts to tell, not zeros.
    """
    response = httpx.get(
        API_URL,
        params={"class": "stock", "identifier": ticker, "kind": kind, "days": history_days()},
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=30,
    )
    reason = refusal_reason(response)
    if reason:
        raise KeyRefused(f"AssetFeed: {reason}")
    response.raise_for_status()
    return {
        date.fromisoformat(point["date"]): point["value"]
        for point in response.json()["data"]["series"]
        if point["value"] is not None
    }


def find_spike(mentions: dict[date, float], today: date) -> tuple[date, float] | None:
    """
    Return (day, ratio) if the latest weekday is a spike, else None.

    ratio is that day's mentions over the median of the earlier weekdays.
    """
    weekdays = sorted(day for day in mentions if day.weekday() < 5)
    if len(weekdays) <= MIN_EARLIER_WEEKDAYS:
        return None
    day = weekdays[-1]
    if (today - day).days > MAX_DATA_AGE_DAYS:
        return None
    usual = median(mentions[earlier] for earlier in weekdays[:-1])
    if usual <= 0:
        return None
    ratio = mentions[day] / usual
    return (day, ratio) if ratio >= SPIKE_RATIO else None


class MentionSpikeBot(Bot):
    def __init__(self):
        super().__init__("MentionSpikeBot", tickers=TICKERS)

    def _last_buy(self, ticker: str) -> datetime | None:
        with get_db_session() as session:
            row = (
                session.query(Trade.timestamp)
                .filter(
                    Trade.bot_name == self.bot_name,
                    Trade.symbol == ticker,
                    Trade.isBuy == True,  # noqa: E712
                )
                .order_by(Trade.timestamp.desc())
                .first()
            )
            return row[0] if row else None

    def _sell_expired(self, today: date) -> int:
        sold = 0
        for ticker in self.tickers:
            if self.dbBot.portfolio.get(ticker, 0) <= 0:
                continue
            bought = self._last_buy(ticker)
            if bought is None or today - bought.date() < timedelta(days=HOLD_DAYS):
                continue
            logger.info("%s: held since %s, selling", ticker, bought.date())
            self.sell(ticker)
            sold += 1
        return sold

    def makeOneIteration(self) -> int:
        today = datetime.now(UTC).date()
        # Exits first: they must not depend on the API being reachable.
        sold = self._sell_expired(today)

        api_key = os.environ.get("ASSETFEED_API_KEY")
        if not api_key:
            raise RuntimeError("ASSETFEED_API_KEY is not set")

        bought = failed = 0
        for ticker in self.tickers:
            if self.dbBot.portfolio.get(ticker, 0) > 0:
                continue
            try:
                spike = find_spike(fetch_series(ticker, "mentions", api_key), today)
                if spike is None:
                    logger.info("%s: no spike in mentions", ticker)
                    continue
                day, ratio = spike
                # Only asked for when talk jumped, to keep requests low.
                mood = fetch_series(ticker, "index", api_key).get(day)
            except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
                logger.warning("%s: AssetFeed request failed: %s", ticker, exc)
                failed += 1
                continue

            if mood is None or mood < MIN_MOOD:
                logger.info("%s: %.1fx usual mentions on %s, but mood is %s - skip", ticker, ratio, day, mood)
                continue

            amount = round(self.dbBot.portfolio.get("USD", 0) * POSITION_SIZE_PCT, 2)
            if amount < 10:
                logger.info("%s: not enough cash to buy", ticker)
                continue
            logger.info("%s: %.1fx usual mentions on %s, mood %s - buying $%.2f", ticker, ratio, day, mood, amount)
            self.buy(ticker, quantity_usd=amount)
            bought += 1

        if failed == len(self.tickers):
            raise RuntimeError("AssetFeed requests failed for every ticker")
        if bought:
            return 1
        return -1 if sold else 0


if __name__ == "__main__":
    run_bot(MentionSpikeBot)  # live data only, no backtest
