"""
Hyperliquid equity-perp data (the trade.xyz HIP-3 dex): public info API, no auth.

Funding history is served back to listing, but candles are capped at the newest
5000 bars per interval, so `capture` stores both in perp_funding / perp_candles.
Also the few yfinance inputs the carry simulator needs (dividends, splits, T-bill
yield). The simulator itself is utils/perp_carry.py.
"""

import logging
import time
from datetime import UTC, datetime

import httpx
import pandas as pd
import yfinance as yf
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .db import PerpCandle, PerpFunding, get_db_session

logger = logging.getLogger(__name__)

API_URL = "https://api.hyperliquid.xyz/info"
DEX = "xyz"
CANDLE_INTERVALS = ("4h", "1h")
REQUEST_PAUSE_SECONDS = 1.0
MAX_RETRIES = 7
FUNDING_PAGE = 500
CANDLE_CAP = 5000

# An explicit allowlist of US-listed single stocks and ADRs: perp coin -> yfinance
# ticker. Never auto-map by name: the dex also lists indices, commodities, ETFs,
# foreign listings and pre-IPO names that merely share a ticker with something else.
_TICKERS = [
    "AAOI",
    "AAPL",
    "AMAT",
    "AMD",
    "AMZN",
    "ARM",
    "ASML",
    "AVGO",
    "BABA",
    "BB",
    "BE",
    "BMNR",
    "BX",
    "COIN",
    "COST",
    "CRCL",
    "CRWD",
    "CRWV",
    "CVX",
    "DELL",
    "DKNG",
    "EBAY",
    "GEV",
    "GLW",
    "GME",
    "GOOGL",
    "HIMS",
    "HOOD",
    "IBM",
    "ICE",
    "INTC",
    "IREN",
    "LITE",
    "LLY",
    "LRCX",
    "META",
    "MRNA",
    "MRVL",
    "MSFT",
    "MSTR",
    "MU",
    "NBIS",
    "NET",
    "NFLX",
    "NOK",
    "NOW",
    "NVDA",
    "ORCL",
    "PANW",
    "PLTR",
    "QCOM",
    "RBLX",
    "RDDT",
    "RIVN",
    "RKLB",
    "SMCI",
    "SNDK",
    "SNOW",
    "TSLA",
    "TSM",
    "TTWO",
    "TWST",
    "UMC",
    "USAR",
    "WDC",
    "WULF",
    "ZM",
]
PERP_EQUITY_UNIVERSE: dict[str, str] = {f"{DEX}:{t}": t for t in _TICKERS}


def _post(body: dict) -> object:
    """One info-API call, paced and retried: the API answers 429 quickly."""
    for attempt in range(MAX_RETRIES):
        time.sleep(REQUEST_PAUSE_SECONDS)
        response = httpx.post(API_URL, json=body, timeout=30)
        if response.status_code == 429 or response.status_code >= 500:
            time.sleep(5 * (attempt + 1))
            continue
        response.raise_for_status()
        return response.json()
    raise RuntimeError(f"Hyperliquid API still failing after {MAX_RETRIES} tries: {body.get('type')}")


def _ms(ts: datetime) -> int:
    return int(ts.replace(tzinfo=UTC).timestamp() * 1000)


def _naive(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, UTC).replace(tzinfo=None)


def funding_pages(coin: str, since: datetime | None = None):
    """Yield pages of funding rows (dicts matching PerpFunding), oldest first."""
    start = _ms(since) + 1 if since else 0
    while True:
        page = _post({"type": "fundingHistory", "coin": coin, "startTime": start})
        if not page:
            return
        yield [
            {
                "coin": coin,
                "ts": _naive(r["time"]),
                "funding_rate": float(r["fundingRate"]),
                "premium": float(r["premium"]),
            }
            for r in page
        ]
        if len(page) < FUNDING_PAGE:
            return
        start = page[-1]["time"] + 1


def fetch_candles(coin: str, interval: str, since: datetime | None = None) -> list[dict]:
    """Completed bars only (dicts matching PerpCandle); at most the newest 5000."""
    now_ms = int(time.time() * 1000)
    request = {"coin": coin, "interval": interval, "startTime": _ms(since) if since else 0, "endTime": now_ms}
    bars = _post({"type": "candleSnapshot", "req": request}) or []
    return [
        {
            "coin": coin,
            "interval": interval,
            "ts": _naive(b["t"]),
            "open": float(b["o"]),
            "high": float(b["h"]),
            "low": float(b["l"]),
            "close": float(b["c"]),
            "volume": float(b["v"]),
        }
        for b in bars
        if b["T"] < now_ms
    ]


def fetch_max_leverage(dex: str = DEX) -> dict[str, int]:
    meta, _ = _post({"type": "metaAndAssetCtxs", "dex": dex})
    return {u["name"]: int(u["maxLeverage"]) for u in meta["universe"]}


def _upsert(model, rows: list[dict], keys: list[str]) -> None:
    if not rows:
        return
    # The API can repeat a key inside one page; Postgres rejects that in one upsert.
    rows = list({tuple(r[k] for k in keys): r for r in rows}.values())
    with get_db_session() as session:
        insert = sqlite_insert if session.bind.dialect.name == "sqlite" else pg_insert
        for i in range(0, len(rows), 500):
            stmt = insert(model).values(rows[i : i + 500])
            updates = {c.name: stmt.excluded[c.name] for c in model.__table__.columns if c.name not in keys}
            session.execute(stmt.on_conflict_do_update(index_elements=keys, set_=updates))


def store_funding(rows: list[dict]) -> None:
    _upsert(PerpFunding, rows, ["coin", "ts"])


def store_candles(rows: list[dict]) -> None:
    _upsert(PerpCandle, rows, ["coin", "interval", "ts"])


def latest_funding_ts() -> dict[str, datetime]:
    with get_db_session() as session:
        stmt = select(PerpFunding.coin, func.max(PerpFunding.ts)).group_by(PerpFunding.coin)
        return dict(session.execute(stmt).all())


def _latest_candle_ts(coin: str, interval: str) -> datetime | None:
    with get_db_session() as session:
        stmt = select(func.max(PerpCandle.ts)).where(PerpCandle.coin == coin, PerpCandle.interval == interval)
        return session.execute(stmt).scalar()


def capture(coins: list[str], budget_seconds: float = 1500) -> tuple[list[str], list[str], list[str]]:
    """
    Bring perp_funding and perp_candles up to date. Returns (done, failed, skipped).

    Coins with the oldest data go first and every page is committed on its own,
    so a first backfill that outruns the budget resumes where it stopped.
    """
    latest = latest_funding_ts()
    started = time.monotonic()
    done, failed, skipped = [], [], []
    for coin in sorted(coins, key=lambda c: latest.get(c) or datetime.min):
        if time.monotonic() - started > budget_seconds:
            skipped.append(coin)
            continue
        try:
            for page in funding_pages(coin, latest.get(coin)):
                store_funding(page)
            for interval in CANDLE_INTERVALS:
                store_candles(fetch_candles(coin, interval, _latest_candle_ts(coin, interval)))
            done.append(coin)
        except Exception:
            logger.exception("Perp capture failed for %s", coin)
            failed.append(coin)
    return done, failed, skipped


def load_funding(coins: list[str], since: datetime) -> dict[str, pd.DataFrame]:
    with get_db_session() as session:
        stmt = select(PerpFunding.coin, PerpFunding.ts, PerpFunding.funding_rate, PerpFunding.premium).where(
            PerpFunding.coin.in_(coins), PerpFunding.ts >= since
        )
        rows = pd.DataFrame(session.execute(stmt).all(), columns=["coin", "ts", "funding_rate", "premium"])
    return {coin: g.drop(columns="coin").set_index("ts").sort_index() for coin, g in rows.groupby("coin")}


def load_candles(coins: list[str], since: datetime, interval: str = "4h") -> dict[str, pd.DataFrame]:
    columns = ["coin", "ts", "open", "high", "low", "close", "volume"]
    with get_db_session() as session:
        stmt = select(*(getattr(PerpCandle, c) for c in columns)).where(
            PerpCandle.coin.in_(coins), PerpCandle.interval == interval, PerpCandle.ts >= since
        )
        rows = pd.DataFrame(session.execute(stmt).all(), columns=columns)
    return {coin: g.drop(columns="coin").set_index("ts").sort_index() for coin, g in rows.groupby("coin")}


def _naive_dates(series: pd.Series) -> pd.Series:
    if series.empty:
        return series
    series = series.copy()
    series.index = pd.DatetimeIndex(series.index).tz_localize(None).normalize()
    return series


def stock_events(coins: list[str], start: datetime) -> tuple[dict[str, pd.Series], dict[str, pd.Series]]:
    """Per coin: cash dividends ($/share, split-adjusted) and split ratios by ex-date, from `start`."""
    dividends, splits = {}, {}
    for coin in coins:
        ticker = yf.Ticker(PERP_EQUITY_UNIVERSE[coin])
        div, spl = _naive_dates(ticker.dividends), _naive_dates(ticker.splits)
        dividends[coin] = div[div.index >= start] if len(div) else div
        splits[coin] = spl[spl.index >= start] if len(spl) else spl
    return dividends, splits


def tbill_yield(start: datetime) -> pd.Series:
    """13-week T-bill yield as a decimal, by date (^IRX). Raises if unavailable."""
    history = yf.Ticker("^IRX").history(start=start.strftime("%Y-%m-%d"), auto_adjust=False)
    if history.empty:
        raise RuntimeError("No ^IRX data: cannot charge the T-bill hurdle")
    return _naive_dates(history["Close"] / 100.0)
