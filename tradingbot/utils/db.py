import logging
import sys
from collections.abc import Generator
from contextlib import contextmanager, suppress
from datetime import UTC, date, datetime
from os import environ
from urllib.parse import quote_plus

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    create_engine,
    text,
)
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.ext.mutable import MutableDict
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.schema import CreateColumn

logger = logging.getLogger(__name__)


def _utcnow_naive() -> datetime:
    """Current UTC time as a NAIVE datetime — the value `datetime.utcnow()` returned.

    Every timestamp column here is a bare `DateTime` (no `timezone=True`), and the
    rows already in production are naive UTC, so the default must stay naive or new
    rows would stop comparing against old ones.

    Two things this replaces. First, `default=datetime.utcnow` as a bare callable:
    still deprecated in 3.12 and still emitting a DeprecationWarning from inside
    SQLAlchemy on every insert, because passing the function rather than calling it
    only moves the call, it does not avoid it. Second, one outlier column that used
    `lambda: datetime.now(UTC)` — an *aware* datetime into a naive column, which
    happened to round-trip correctly only because the value was already UTC.
    """
    return datetime.now(UTC).replace(tzinfo=None)


def _database_url() -> str:
    """Build database URL from POSTGRES_URI or from cluster components (POSTGRES_HOST, etc.)."""
    uri = environ.get("POSTGRES_URI")
    if uri:
        return "postgresql+psycopg2://" + uri
    host = environ.get("POSTGRES_HOST")
    if host:
        user = environ.get("POSTGRES_USER", "postgres")
        password = environ.get("POSTGRES_PASSWORD", "")
        port = environ.get("POSTGRES_PORT", "5432")
        database = environ.get("POSTGRES_DATABASE", "postgres")
        # Quote password for special characters (e.g. &, $)
        user_esc = quote_plus(user)
        password_esc = quote_plus(password)
        uri = f"{user_esc}:{password_esc}@{host}:{port}/{database}"
        return "postgresql+psycopg2://" + uri
    if "pytest" in sys.modules or any("pytest" in arg for arg in sys.argv):
        return "postgresql+psycopg2://ci:ci@localhost:5432/ci"
    raise KeyError("Set POSTGRES_URI or (POSTGRES_HOST + POSTGRES_PASSWORD) for database connection")


DATABASE_URL = _database_url()
engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    pool_recycle=3600,
    connect_args={
        "keepalives": 1,
        "keepalives_idle": 30,
        "keepalives_interval": 10,
        "keepalives_count": 5,
    },
    # echo=True # debugging
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


### MODELS
class Bot(Base):
    """
    Bot model representing a trading bot instance.

    Attributes:
        name: Unique bot name (primary key)
        description: Optional description of the bot
        portfolio: JSON dictionary representing portfolio holdings (default: {"USD": 10000})
                  Format: {"USD": cash_amount, "SYMBOL": quantity, ...}
        created_at: Timestamp when bot was created
        updated_at: Timestamp when bot was last updated
    """

    __tablename__ = "bots"

    name: Mapped[str] = mapped_column(String, primary_key=True)
    description: Mapped[str | None] = mapped_column(String, nullable=True)
    portfolio: Mapped[dict] = mapped_column(MutableDict.as_mutable(JSON), nullable=True, default=lambda: {"USD": 10000})
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)
    # onupdate, not just default: without it the column is stamped once at INSERT
    # and never moves, so it recorded creation time under an "updated" name. That
    # made it useless for the one question it gets asked — "is this bot still
    # trading?" — e.g. SynthesizedHyperConvexityBot traded 2026-08-11 while its
    # updated_at still read 2026-03-22. Rows written before this stay stale; only
    # the next portfolio write corrects each one.
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive, onupdate=_utcnow_naive)


class Trade(Base):
    """
    Trade model representing a single trade execution.

    Attributes:
        id: Auto-incrementing trade ID (primary key)
        bot_name: Name of the bot that executed the trade (foreign key to Bot.name)
        symbol: Trading symbol (e.g., "QQQ", "EURUSD=X")
        isBuy: True for buy orders, False for sell orders
        quantity: Number of shares/units traded
        price: Price per unit at time of trade
        timestamp: Timestamp when trade was executed
        profit: MISNOMER — this is the net cash proceeds credited on a sell,
            NOT realized P&L. No cost basis is tracked anywhere, so summing this
            column does not give profit. NULL on buys.
        action: Optional trade action: "BUY", "SELL", "SHORT", or "COVER" (nullable)
    """

    __tablename__ = "trades"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    bot_name: Mapped[str | None] = mapped_column(String, ForeignKey("bots.name"))
    symbol: Mapped[str | None] = mapped_column(String)
    isBuy: Mapped[bool | None] = mapped_column(Boolean)
    quantity: Mapped[float | None] = mapped_column(Float)
    price: Mapped[float | None] = mapped_column(Float)
    timestamp: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)
    profit: Mapped[float | None] = mapped_column(Float, nullable=True)
    action: Mapped[str | None] = mapped_column(String, nullable=True)


class HistoricData(Base):
    """
    Historic market data model for storing OHLCV data.

    `interval` is part of the primary key, and must stay that way. Without it the
    key is (symbol, timestamp), which lets a symbol's 1-minute and daily bars
    collide in one pile: xauzenbot writes ^XAU at 1m every 5 minutes, so a later
    request for interval="1d" silently returned 74k one-minute rows and every TA
    indicator computed on top of them was meaningless. Reads MUST filter on
    interval, and writes MUST set it.

    Attributes:
        symbol: Trading symbol (primary key, part of composite key)
        interval: Bar size the row was fetched at, e.g. "1m", "1d", "1wk"
                  (primary key, part of composite key)
        timestamp: Timestamp of the data point (primary key, part of composite key)
        open: Opening price
        high: Highest price
        low: Lowest price
        close: Closing price
        volume: Trading volume
    """

    __tablename__ = "historic_data"

    symbol: Mapped[str] = mapped_column(String, primary_key=True)
    interval: Mapped[str] = mapped_column(String, primary_key=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime, primary_key=True)
    open: Mapped[float | None] = mapped_column(Float)
    high: Mapped[float | None] = mapped_column(Float)
    low: Mapped[float | None] = mapped_column(Float)
    close: Mapped[float | None] = mapped_column(Float)
    volume: Mapped[float | None] = mapped_column(Float)


class RunLog(Base):
    """
    Run log model for tracking bot execution history.

    Attributes:
        id: Auto-incrementing log ID (primary key)
        bot_name: Name of the bot (foreign key to Bot.name)
        start_time: Timestamp when the run started
        success: Whether the run completed successfully
        result: Result message (nullable, contains decision/error info)
    """

    __tablename__ = "run_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    bot_name: Mapped[str | None] = mapped_column(String, ForeignKey("bots.name"))
    start_time: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)
    success: Mapped[bool | None] = mapped_column(Boolean, default=False)
    result: Mapped[str | None] = mapped_column(String, nullable=True)


class PortfolioWorth(Base):
    """
    Portfolio worth model for tracking portfolio value over time.

    Attributes:
        bot_name: Name of the bot (primary key, part of composite key, foreign key to Bot.name)
        date: Date of the portfolio valuation (primary key, part of composite key)
        portfolio_worth: Total portfolio value in USD
        holdings: JSON dictionary of holdings at this date
        created_at: Timestamp when this record was created
    """

    __tablename__ = "portfolio_worth"

    bot_name: Mapped[str] = mapped_column(String, ForeignKey("bots.name"), primary_key=True)
    date: Mapped[datetime] = mapped_column(DateTime, primary_key=True)
    portfolio_worth: Mapped[float] = mapped_column(Float, nullable=False)
    holdings: Mapped[dict] = mapped_column(MutableDict.as_mutable(JSON), nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class BotAlphaReport(Base):
    """
    Weekly alpha vs QQQ per bot over its own live window (utils/alpha_report.py).

    Written by the `alphareport` CronJob from portfolio_worth. Weekend rows and
    day pairs more than 4 days apart are dropped, and the benchmark is
    Benchmark_QQQ over the same dates. One row per bot per report date, so the
    table is also a history of how each verdict evolved.
    Verdicts: "edge" (t >= 2), "pause candidate" (t <= -2), "levered QQQ"
    (corr >= 0.8, beta >= 1.5), "QQQ clone" (beta and corr >= 0.8), "unproven",
    "too short" (< 60 daily returns).
    """

    __tablename__ = "bot_alpha_report"
    __table_args__ = (UniqueConstraint("report_date", "bot_name", name="uq_bot_alpha_report_date_bot"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    report_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    bot_name: Mapped[str] = mapped_column(String, nullable=False, index=True)
    window_start: Mapped[date] = mapped_column(Date, nullable=False)
    window_end: Mapped[date] = mapped_column(Date, nullable=False)
    n_obs: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    alpha: Mapped[float | None] = mapped_column(Float, nullable=True)  # annualised
    alpha_t: Mapped[float | None] = mapped_column(Float, nullable=True)
    beta: Mapped[float | None] = mapped_column(Float, nullable=True)
    corr: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_dd: Mapped[float | None] = mapped_column(Float, nullable=True)
    bot_return: Mapped[float | None] = mapped_column(Float, nullable=True)
    qqq_return: Mapped[float | None] = mapped_column(Float, nullable=True)
    verdict: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class PropChallengeSim(Base):
    """
    Daily snapshot of a forward paper prop-firm challenge (utils/prop_forward.py).

    The `propsimlive` CronJob replays the live sleeve returns (portfolio_worth) since the
    sim's start date through a firm's rules and leverage, and writes one row per sim per
    day. `equity`, `limit_equity` and `target_equity` are in the current stage's units,
    where 1.0 is that stage's starting balance. `status` is "running", "breached" or
    "funded". The table is a history of how each sim evolved.
    """

    __tablename__ = "prop_challenge_sim"
    __table_args__ = (UniqueConstraint("as_of", "sim_name", name="uq_prop_challenge_sim_asof_name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    as_of: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    sim_name: Mapped[str] = mapped_column(String, nullable=False, index=True)
    preset: Mapped[str] = mapped_column(String, nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)
    leverage: Mapped[float] = mapped_column(Float, nullable=False)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    stage: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    trading_days: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    stage_day: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    equity: Mapped[float | None] = mapped_column(Float, nullable=True)
    limit_equity: Mapped[float | None] = mapped_column(Float, nullable=True)
    target_equity: Mapped[float | None] = mapped_column(Float, nullable=True)
    cum_return: Mapped[float | None] = mapped_column(Float, nullable=True)
    payouts_usd: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class StockNews(Base):
    """
    Stock news model for storing news articles per symbol from yfinance.

    Attributes:
        symbol: Trading symbol
        title: Article title
        link: Article URL (unique per symbol)
        publisher: Publisher name (nullable)
        publisher_url: Publisher URL (nullable)
        published_at: When the article was published (UTC)
        related_tickers: JSON array of related tickers (nullable)
        created_at: When this record was created
    """

    __tablename__ = "stock_news"
    __table_args__ = (
        UniqueConstraint("symbol", "link", name="uq_stock_news_symbol_link"),
        Index("ix_stock_news_symbol_published_at", "symbol", "published_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String, nullable=False, index=True)
    title: Mapped[str] = mapped_column(String, nullable=False)
    link: Mapped[str] = mapped_column(String, nullable=False)
    publisher: Mapped[str | None] = mapped_column(String, nullable=True)
    publisher_url: Mapped[str | None] = mapped_column(String, nullable=True)
    published_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    related_tickers: Mapped[list | None] = mapped_column(JSON, nullable=True)
    acted_on: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class StockEarnings(Base):
    """
    Stock earnings model for storing earnings dates and results from yfinance.

    Attributes:
        symbol: Trading symbol
        report_date: Earnings report date
        eps_estimate: Estimated EPS (nullable)
        reported_eps: Reported EPS (nullable)
        surprise_pct: Surprise percentage (nullable)
        fiscal_period: Fiscal period if available (nullable)
        after_close: True = after the close, False = before the open, None = unknown
            (yfinance stamps an unknown time as bare midnight New York)
        created_at: When this record was created

    report_date keeps the time of day, stored as naive UTC (16:00 New York is
    20:00 UTC). Rows are upserted: an estimate-only row gets its actual EPS and
    surprise filled in once the report is out.
    """

    __tablename__ = "stock_earnings"
    __table_args__ = (UniqueConstraint("symbol", "report_date", name="uq_stock_earnings_symbol_report_date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String, nullable=False, index=True)
    report_date: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    eps_estimate: Mapped[float | None] = mapped_column(Float, nullable=True)
    reported_eps: Mapped[float | None] = mapped_column(Float, nullable=True)
    surprise_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    fiscal_period: Mapped[str | None] = mapped_column(String, nullable=True)
    after_close: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class DividendEvent(Base):
    """
    One ex-dividend date per symbol, past and next scheduled.

    Written daily by corporateeventssnapshot (utils/corporate_events.py): past
    ex-dates and amounts from yfinance's dividend history (source "history"),
    plus the next announced ex-date from its calendar with the last amount paid
    (source "calendar", replaced by the paid amount once it is history). Read by
    the early-assignment checks and the short-call bots.
    """

    __tablename__ = "dividend_events"
    __table_args__ = (UniqueConstraint("symbol", "ex_date", name="uq_dividend_events_symbol_ex_date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String, nullable=False, index=True)
    ex_date: Mapped[date] = mapped_column(Date, nullable=False)
    amount: Mapped[float] = mapped_column(Float, nullable=False)
    source: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class CorporateEventRefresh(Base):
    """
    When a symbol's earnings and dividends were last refreshed from yfinance.

    It is what lets readers trust the tables. A recent row means an empty answer
    is real (a stock that pays no dividend), not a gap, so no yfinance fallback.
    """

    __tablename__ = "corporate_event_refresh"

    symbol: Mapped[str] = mapped_column(String, primary_key=True)
    refreshed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    n_earnings: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    n_dividends: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class SplitEvent(Base):
    """
    A stock split, as yfinance reports it on its ex-date (utils/splits.py).

    ratio is new shares per old share: 8.0 for an 8:1 split, 0.2 for a 1:5
    reverse split. pre_split_close is the last close before the ex-date in
    pre-split units; it tells ex-date trades made at old prices from ones made
    at new prices. history_adjusted_at is set once historic_data rows written
    before the split were rescaled (or found not to need it).
    """

    __tablename__ = "split_events"

    symbol: Mapped[str] = mapped_column(String, primary_key=True)
    ex_date: Mapped[date] = mapped_column(Date, primary_key=True)
    ratio: Mapped[float] = mapped_column(Float, nullable=False)
    pre_split_close: Mapped[float | None] = mapped_column(Float, nullable=True)
    detected_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)
    history_adjusted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class AppliedSplit(Base):
    """
    One split applied to one bot's book. The primary key is what stops a split
    being applied twice. A row with qty_at_ex == 0 records that the bot did not
    hold the symbol, so it is not checked again.

    qty_added is the share count added (negative for a reverse split).
    cash_credit is set only by a late repair that refunded the lost value in
    cash instead of shares (scripts/onetime_repair_split.py). note lists any
    option contracts converted.
    """

    __tablename__ = "applied_splits"

    bot_name: Mapped[str] = mapped_column(String, ForeignKey("bots.name"), primary_key=True)
    symbol: Mapped[str] = mapped_column(String, primary_key=True)
    ex_date: Mapped[date] = mapped_column(Date, primary_key=True)
    ratio: Mapped[float] = mapped_column(Float, nullable=False)
    qty_at_ex: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    qty_added: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    cash_credit: Mapped[float | None] = mapped_column(Float, nullable=True)
    note: Mapped[str | None] = mapped_column(String, nullable=True)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class CashAdjustment(Base):
    """
    Cash adjustment model for recording borrow fees, dividends in lieu, etc.
    Composite primary key: (bot_name, date, symbol, kind).

    Attributes:
        bot_name: Name of the bot (foreign key to Bot.name, primary key)
        date: Calendar date of the adjustment (primary key)
        symbol: Trading symbol (primary key)
        kind: Type of adjustment, e.g. "borrow_fee", "dividend" (primary key)
        amount: Amount in USD (positive = credit, negative = debit)
        created_at: Timestamp when record was created
    """

    __tablename__ = "cash_adjustments"

    bot_name: Mapped[str] = mapped_column(String, ForeignKey("bots.name"), primary_key=True)
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    symbol: Mapped[str] = mapped_column(String, primary_key=True)
    kind: Mapped[str] = mapped_column(String, primary_key=True)
    amount: Mapped[float] = mapped_column(Float, nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class StockInsiderTrade(Base):
    """
    Stock insider trade model for storing insider transactions from yfinance.

    Attributes:
        symbol: Trading symbol
        transaction_date: Date of the transaction
        insider_name: Name of the insider (nullable)
        transaction_type: Type e.g. Purchase, Sale (nullable)
        shares: Number of shares (nullable)
        value: Transaction value if available (nullable)
        created_at: When this record was created
    """

    __tablename__ = "stock_insider_trades"
    __table_args__ = (
        UniqueConstraint(
            "symbol",
            "transaction_date",
            "insider_name",
            "transaction_type",
            "shares",
            name="uq_stock_insider_trades_key",
        ),
        Index("ix_stock_insider_trades_symbol_transaction_date", "symbol", "transaction_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String, nullable=False, index=True)
    transaction_date: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    insider_name: Mapped[str | None] = mapped_column(String, nullable=True)
    transaction_type: Mapped[str | None] = mapped_column(String, nullable=True)
    shares: Mapped[float | None] = mapped_column(Float, nullable=True)
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class OptionQuote(Base):
    """
    One row per option contract per chain snapshot, from yfinance option_chain().

    Written when a bot trades or values an option (see utils/options.py), and
    once a day for the option-capture universe by the optionchainsnapshot
    CronJob (utils/option_capture.py). yfinance serves no historical chains, so
    this table is the only history an options backtest could ever be built from.

    Attributes:
        underlying: Underlying ticker, e.g. "AAPL"
        contract_symbol: OCC symbol, e.g. "AAPL251017C00150000" — the portfolio key
        expiration: Expiry date (naive UTC midnight)
        option_type: "C" or "P"
        strike: Strike price
        bid / ask / last_price: Per-SHARE premium (one contract = 100 shares)
        underlying_price: The underlying's price in the same fetch (NULL on rows
            stored before 2026-09-26): what moneyness and IV are measured from
        snapshot_at: When the chain was fetched; all rows of one fetch share it
    """

    __tablename__ = "option_quotes"
    # The unique constraint is already an index on (contract_symbol,
    # snapshot_at); a second identical index only doubled the write cost and
    # disk of the largest-growing table (dropped in _migrate_schema).
    __table_args__ = (UniqueConstraint("contract_symbol", "snapshot_at", name="uq_option_quotes_contract_snapshot"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    underlying: Mapped[str] = mapped_column(String, nullable=False, index=True)
    contract_symbol: Mapped[str] = mapped_column(String, nullable=False)
    expiration: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    option_type: Mapped[str] = mapped_column(String(1), nullable=False)
    strike: Mapped[float] = mapped_column(Float, nullable=False)
    bid: Mapped[float | None] = mapped_column(Float, nullable=True)
    ask: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    volume: Mapped[float | None] = mapped_column(Float, nullable=True)
    open_interest: Mapped[float | None] = mapped_column(Float, nullable=True)
    implied_volatility: Mapped[float | None] = mapped_column(Float, nullable=True)
    underlying_price: Mapped[float | None] = mapped_column(Float, nullable=True)
    snapshot_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class StockFundamentalsSnapshot(Base):
    """
    One row per symbol per day: valuation and ownership fundamentals as yfinance
    reported them ON THAT DAY.

    yfinance only serves today's values, so without this table there is no
    point-in-time fundamental history at all — and any backtest using today's
    P/E for 2021 would be look-ahead. Written daily by
    tradingbot/fundamentalssnapshot.py; read through utils/fundamentals.py,
    which raises FundamentalsNotAvailable for dates before capture began.

    Every modelled field is nullable (yfinance omits keys freely, e.g. no
    forward P/E for a loss-maker). `info` keeps the raw payload so a field not
    modelled today can still be backfilled from history later.
    """

    __tablename__ = "stock_fundamentals"
    __table_args__ = (UniqueConstraint("symbol", "snapshot_date", name="uq_stock_fundamentals_symbol_date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String, nullable=False, index=True)
    snapshot_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    market_cap: Mapped[float | None] = mapped_column(Float, nullable=True)
    enterprise_value: Mapped[float | None] = mapped_column(Float, nullable=True)
    trailing_pe: Mapped[float | None] = mapped_column(Float, nullable=True)
    forward_pe: Mapped[float | None] = mapped_column(Float, nullable=True)
    peg_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_to_book: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_to_sales: Mapped[float | None] = mapped_column(Float, nullable=True)
    ev_to_ebitda: Mapped[float | None] = mapped_column(Float, nullable=True)
    ebitda: Mapped[float | None] = mapped_column(Float, nullable=True)
    free_cashflow: Mapped[float | None] = mapped_column(Float, nullable=True)
    fcf_yield: Mapped[float | None] = mapped_column(Float, nullable=True)
    return_on_equity: Mapped[float | None] = mapped_column(Float, nullable=True)
    debt_to_equity: Mapped[float | None] = mapped_column(Float, nullable=True)
    shares_outstanding: Mapped[float | None] = mapped_column(Float, nullable=True)
    float_shares: Mapped[float | None] = mapped_column(Float, nullable=True)
    held_pct_institutions: Mapped[float | None] = mapped_column(Float, nullable=True)
    held_pct_insiders: Mapped[float | None] = mapped_column(Float, nullable=True)
    short_pct_float: Mapped[float | None] = mapped_column(Float, nullable=True)
    info: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class MacroEvent(Base):
    """
    One scheduled macro release: an FOMC decision, a CPI print or a jobs report.

    Filled weekly from FRED's release calendar (utils/macro_calendar.py, including
    future scheduled dates), read by option bots that avoid opening short vol right
    before one.
    """

    __tablename__ = "macro_events"
    __table_args__ = (UniqueConstraint("kind", "event_date", name="uq_macro_events_kind_date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)  # FOMC / CPI / NFP
    event_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    source: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class PredictionMarketSnapshot(Base):
    """
    One daily price of one prediction-market contract (Kalshi or Polymarket).

    `date` is the US/Eastern day the price covers; `observed_at` is when it was
    observed (a Kalshi daily candle's end, midnight ET after `date`). A backtest
    may only use a row on a bar that closes after `observed_at`: a candle that
    covers day D ends after D's 16:00 close, so D's bar must not see it. See
    utils/prediction_market_features.py.

    Filled daily by tradingbot/predictionmarketsnapshot.py for the curated
    series in utils/prediction_market_series.py; `--backfill` pulls history.
    """

    __tablename__ = "prediction_market_snapshots"
    __table_args__ = (
        UniqueConstraint("venue", "market_ticker", "date", name="uq_prediction_market_snapshots_market_date"),
        Index("ix_prediction_market_snapshots_series_date", "series", "date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    date: Mapped[date] = mapped_column(Date, nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)  # naive UTC
    venue: Mapped[str] = mapped_column(String, nullable=False)  # kalshi / polymarket
    series: Mapped[str] = mapped_column(String, nullable=False)  # curated key, e.g. fed_rate
    event_ticker: Mapped[str | None] = mapped_column(String, nullable=True)
    market_ticker: Mapped[str] = mapped_column(String, nullable=False)
    label: Mapped[str | None] = mapped_column(String, nullable=True)  # outcome name of an event contract
    # close_above / close_below / range / touch / event
    contract_type: Mapped[str] = mapped_column(String, nullable=False)
    strike: Mapped[float | None] = mapped_column(Float, nullable=True)
    strike_cap: Mapped[float | None] = mapped_column(Float, nullable=True)
    expiry: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # naive UTC close time
    prob: Mapped[float | None] = mapped_column(Float, nullable=True)  # yes price, 0..1
    bid: Mapped[float | None] = mapped_column(Float, nullable=True)
    ask: Mapped[float | None] = mapped_column(Float, nullable=True)
    volume: Mapped[float | None] = mapped_column(Float, nullable=True)
    open_interest: Mapped[float | None] = mapped_column(Float, nullable=True)
    result: Mapped[str | None] = mapped_column(String, nullable=True)  # yes / no once settled
    captured_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class WorldEvent(Base):
    """
    One sighting of a world event (headline, quake, filing, Telegram squawk) by one source.

    The same story arrives from several sources; each sighting is its own row so
    "which source is first" is a GROUP BY on `dedupe_key`. `is_first` marks the first
    sighting of a key in the past 24h and is the only one that gets price snapshots.

    Latency columns: `source_ts` is when the publisher says it was published,
    `received_at` when WE got it. `received_at - source_ts` is the feed's delay;
    it is NULL-safe (some feeds carry no timestamp). Written by
    tradingbot/eventlogger.py (utils/world_events.py). No trading reads this yet.
    `event_class` is reserved for the later LLM labelling step and stays NULL.
    """

    __tablename__ = "world_events"
    __table_args__ = (
        UniqueConstraint("source", "external_id", name="uq_world_events_source_external_id"),
        Index("ix_world_events_dedupe_key", "dedupe_key"),
        Index("ix_world_events_received_at", "received_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String, nullable=False)  # e.g. rss:fed, alpaca, telegram:-100..
    external_id: Mapped[str] = mapped_column(String, nullable=False)
    dedupe_key: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    body: Mapped[str | None] = mapped_column(String, nullable=True)
    url: Mapped[str | None] = mapped_column(String, nullable=True)
    symbols: Mapped[str | None] = mapped_column(String, nullable=True)  # comma-separated, if the source tags any
    source_ts: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # naive UTC
    received_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)  # naive UTC
    is_first: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    event_class: Mapped[str | None] = mapped_column(String, nullable=True)
    acted_on: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class EventPriceSnapshot(Base):
    """
    Price of one watchlist symbol at a fixed offset after a first-sighting event.

    `offset_s` is the scheduled offset (0, 60, 300, ...); `fetched_at` when the price
    was really read; `bar_ts` the timestamp of the 1-minute bar it came from. A
    `bar_ts` far behind `fetched_at` is stale data (closed market, slow feed), not a
    flat reaction. Study code must filter on `fetched_at - bar_ts`.
    """

    __tablename__ = "event_price_snapshots"
    __table_args__ = (
        UniqueConstraint("event_id", "offset_s", "symbol", name="uq_event_price_snapshots_event_offset_symbol"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("world_events.id"), nullable=False, index=True)
    offset_s: Mapped[int] = mapped_column(Integer, nullable=False)
    symbol: Mapped[str] = mapped_column(String, nullable=False)
    price: Mapped[float | None] = mapped_column(Float, nullable=True)  # NULL = no bar available
    bar_ts: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # naive UTC
    fetched_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class BuybackEvent(Base):
    """
    Form 8-K share repurchase / buyback authorization event.

    Captured from SEC EDGAR 8-K filings (Item 8.01 or 7.01) by tradingbot/buybackscan.py
    and traded by BuybackDriftBot.
    """

    __tablename__ = "buyback_events"
    __table_args__ = (UniqueConstraint("accession", name="uq_buyback_events_accession"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String, nullable=False, index=True)
    accession: Mapped[str] = mapped_column(String, nullable=False)
    filed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    source_url: Mapped[str | None] = mapped_column(String, nullable=True)
    snippet: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class Sc13dEvent(Base):
    """
    Initial Schedule 13D filing against an S&P 100/400/600 name.

    Captured from SEC EDGAR by tradingbot/sc13dscan.py and traded by Activist13DBot, which holds only the rows
    with ``fund_like`` set. ``filers`` is the cover-page reporting-person text, and ``fund_like`` is the keyword
    classifier of utils/sc13d_rules.py. A ``_HEARTBEAT`` row (``filed_at`` in 1970) is refreshed by each
    successful scan so a quiet market is not mistaken for a dead scanner.
    """

    __tablename__ = "sc13d_events"
    __table_args__ = (UniqueConstraint("accession", name="uq_sc13d_events_accession"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String, nullable=False, index=True)
    accession: Mapped[str] = mapped_column(String, nullable=False)
    filed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    fund_like: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    filers: Mapped[str | None] = mapped_column(String, nullable=True)
    source_url: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class VolSurfaceSnapshot(Base):
    """
    One row per underlying per day: the option_quotes chain condensed into the
    numbers a vol strategy ranks on.

    IVs are solved from mid prices (never yfinance's own), constant-maturity by
    interpolating total variance between listed expiries. Written after the daily
    chain capture (utils/vol_surface.py); without it an IV rank would need the
    35k raw quote rows of every past day.
    """

    __tablename__ = "vol_surface"
    __table_args__ = (UniqueConstraint("underlying", "snapshot_date", name="uq_vol_surface_underlying_date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    underlying: Mapped[str] = mapped_column(String, nullable=False, index=True)
    snapshot_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    spot: Mapped[float | None] = mapped_column(Float, nullable=True)
    atm_iv_7: Mapped[float | None] = mapped_column(Float, nullable=True)
    atm_iv_30: Mapped[float | None] = mapped_column(Float, nullable=True)
    atm_iv_60: Mapped[float | None] = mapped_column(Float, nullable=True)
    atm_iv_90: Mapped[float | None] = mapped_column(Float, nullable=True)
    atm_iv_180: Mapped[float | None] = mapped_column(Float, nullable=True)
    iv_25p_30: Mapped[float | None] = mapped_column(Float, nullable=True)
    iv_25c_30: Mapped[float | None] = mapped_column(Float, nullable=True)
    rr25_30: Mapped[float | None] = mapped_column(Float, nullable=True)  # 25d put IV - 25d call IV
    fly25_30: Mapped[float | None] = mapped_column(Float, nullable=True)  # wings avg - ATM
    cp_spread_30: Mapped[float | None] = mapped_column(Float, nullable=True)  # call IV - put IV, same strikes
    term_slope: Mapped[float | None] = mapped_column(Float, nullable=True)  # atm_iv_90 / atm_iv_30
    fair_vol_30: Mapped[float | None] = mapped_column(Float, nullable=True)  # HAR forecast, 30d
    vrp_30: Mapped[float | None] = mapped_column(Float, nullable=True)  # atm_iv_30 - fair_vol_30
    pc_volume: Mapped[float | None] = mapped_column(Float, nullable=True)
    pc_oi: Mapped[float | None] = mapped_column(Float, nullable=True)
    gex_usd: Mapped[float | None] = mapped_column(Float, nullable=True)  # dealer $ gamma per 1% move
    max_pain: Mapped[float | None] = mapped_column(Float, nullable=True)
    unusual_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    n_contracts: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class ImpliedCorrelation(Base):
    """
    Daily implied correlation of an index against its largest captured members:
    (σ_I² − Σwᵢ²σᵢ²) / Σ_{i≠j} wᵢwⱼσᵢσⱼ from 30-day ATM IVs, market-cap weights
    normalised over the names that had a surface that day. An approximation of
    Cboe's COR indices over 50 names, not the full index.
    """

    __tablename__ = "implied_correlation"
    __table_args__ = (UniqueConstraint("index_symbol", "snapshot_date", name="uq_implied_correlation_index_date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    index_symbol: Mapped[str] = mapped_column(String, nullable=False)
    snapshot_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    index_iv: Mapped[float | None] = mapped_column(Float, nullable=True)
    n_names: Mapped[int | None] = mapped_column(Integer, nullable=True)
    weight_coverage: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class OptionRiskSnapshot(Base):
    """
    Daily risk of each option bot's book per underlying: dollar greeks, stress
    P&L under spot/vol shocks, max loss and reserved margin (utils/option_risk.py).
    """

    __tablename__ = "option_risk"
    __table_args__ = (
        UniqueConstraint("bot_name", "underlying", "snapshot_date", name="uq_option_risk_bot_underlying_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    bot_name: Mapped[str] = mapped_column(String, nullable=False, index=True)
    underlying: Mapped[str] = mapped_column(String, nullable=False)
    snapshot_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    spot: Mapped[float | None] = mapped_column(Float, nullable=True)
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    delta_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    gamma_usd: Mapped[float | None] = mapped_column(Float, nullable=True)  # $ delta change per 1% move
    vega: Mapped[float | None] = mapped_column(Float, nullable=True)  # $ per vol point
    theta: Mapped[float | None] = mapped_column(Float, nullable=True)  # $ per day
    stress_down20: Mapped[float | None] = mapped_column(Float, nullable=True)
    stress_down10: Mapped[float | None] = mapped_column(Float, nullable=True)
    stress_up10: Mapped[float | None] = mapped_column(Float, nullable=True)
    stress_vol_up10: Mapped[float | None] = mapped_column(Float, nullable=True)
    stress_crash: Mapped[float | None] = mapped_column(Float, nullable=True)  # -20% spot, +30 vol pts
    max_loss: Mapped[float | None] = mapped_column(Float, nullable=True)
    margin: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class MispricingScanRow(Base):
    """
    One candidate from the daily vol-mispricing scan (utils/mispricing_scan.py).

    kind: "vrp" (ATM IV vs forecast, z-scored against its own history), "svi"
    (a strike off an arbitrage-free SVI fit by more than half its spread),
    "event" (implied vs historical earnings move) or "parity" (a quote pair
    outside the American put-call band: bad data, never traded).
    """

    __tablename__ = "option_mispricing_scan"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scan_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    underlying: Mapped[str] = mapped_column(String, nullable=False, index=True)
    expiry: Mapped[date | None] = mapped_column(Date, nullable=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    strike: Mapped[float | None] = mapped_column(Float, nullable=True)
    right: Mapped[str | None] = mapped_column(String(1), nullable=True)
    iv: Mapped[float | None] = mapped_column(Float, nullable=True)
    fair: Mapped[float | None] = mapped_column(Float, nullable=True)
    z: Mapped[float | None] = mapped_column(Float, nullable=True)
    half_spread_vol: Mapped[float | None] = mapped_column(Float, nullable=True)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    note: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class BacktestResult(Base):
    __tablename__ = "backtest_results"
    __table_args__ = (UniqueConstraint("bot_name", "symbol", "interval", "metric", name="uq_backtest_results_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    bot_name: Mapped[str] = mapped_column(String, nullable=False, index=True)
    symbol: Mapped[str | None] = mapped_column(String, nullable=True)
    interval: Mapped[str | None] = mapped_column(String, nullable=True)
    period: Mapped[str | None] = mapped_column(String, nullable=True)
    metric: Mapped[str] = mapped_column(String, nullable=False)  # "best_sharpe" or "best_yearly_return"
    params: Mapped[dict | None] = mapped_column(MutableDict.as_mutable(JSON), default=lambda: {})
    yearly_return: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    sharpe_ratio: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    nrtrades: Mapped[int | None] = mapped_column(Integer, nullable=True)
    maxdrawdown: Mapped[float | None] = mapped_column(Float, nullable=True)
    buy_hold_return: Mapped[float | None] = mapped_column(Float, nullable=True)
    sortino_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    calmar_ratio: Mapped[float | None] = mapped_column(Float, nullable=True)
    win_rate: Mapped[float | None] = mapped_column(Float, nullable=True)  # fraction 0.0–1.0
    volatility: Mapped[float | None] = mapped_column(Float, nullable=True)  # annualized
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class BacktestTrial(Base):
    """
    Registry of backtest trials / parameter evaluations (Step S1d).

    Appended on every backtest / tune trial when record_trial=True.
    No threshold changes anywhere; bookkeeping only.

    Attributes:
        id: Auto-incrementing primary key
        bot: Bot name
        params_hash: Deterministic hash of parameters
        date: Execution timestamp of the trial
        alpha: Annualised alpha vs benchmark (nullable)
        alpha_t: t-statistic of alpha (nullable)
        beta: Benchmark beta (nullable)
        n: Number of return observations / bars evaluated (nullable)
        created_at: Creation timestamp
    """

    __tablename__ = "backtest_trials"
    __table_args__ = (Index("ix_backtest_trials_bot_date", "bot", "date"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    bot: Mapped[str] = mapped_column(String, nullable=False, index=True)
    params_hash: Mapped[str] = mapped_column(String, nullable=False, index=True)
    date: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=_utcnow_naive)
    alpha: Mapped[float | None] = mapped_column(Float, nullable=True)
    alpha_t: Mapped[float | None] = mapped_column(Float, nullable=True)
    beta: Mapped[float | None] = mapped_column(Float, nullable=True)
    n: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)

    def __init__(self, **kwargs):
        if "bot_name" in kwargs and "bot" not in kwargs:
            kwargs["bot"] = kwargs.pop("bot_name")
        super().__init__(**kwargs)

    @property
    def bot_name(self) -> str:
        return self.bot


class KronosPrediction(Base):
    """
    Kronos foundation-model OHLCV forecast for a future date.

    Written daily by kronosbot after market close.
    Bots can query this table to use model-based price signals.

    Attributes:
        id: Auto-incrementing primary key
        symbol: Trading symbol (e.g. "SPY", "AAPL", "EURUSD=X")
        model_name: HuggingFace model ID used (e.g. "NeoQuasar/Kronos-mini")
        interval: Input OHLCV interval (e.g. "1d")
        prediction_made_at: UTC timestamp when inference was run
        target_date: The future date being forecast
        predicted_open: Predicted open price
        predicted_high: Predicted high price
        predicted_low: Predicted low price
        predicted_close: Predicted close price
        predicted_volume: Predicted volume (nullable — may be zero for some symbols)
        horizon_days: Steps ahead of the model's last input bar that this row represents
            (1 = the first forecast bar). Usually one trading day per step, but when the
            input history is stale the first steps are dropped before writing, so the
            lowest horizon_days stored for a symbol can be greater than 1.
    """

    __tablename__ = "kronos_predictions"
    __table_args__ = (
        UniqueConstraint("symbol", "target_date", "model_name", name="uq_kronos_predictions_key"),
        Index("ix_kronos_predictions_symbol_target_date", "symbol", "target_date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    symbol: Mapped[str] = mapped_column(String, nullable=False, index=True)
    model_name: Mapped[str] = mapped_column(String, nullable=False)
    interval: Mapped[str] = mapped_column(String, nullable=False)
    prediction_made_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    target_date: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    predicted_open: Mapped[float] = mapped_column(Float, nullable=False)
    predicted_high: Mapped[float] = mapped_column(Float, nullable=False)
    predicted_low: Mapped[float] = mapped_column(Float, nullable=False)
    predicted_close: Mapped[float] = mapped_column(Float, nullable=False)
    predicted_volume: Mapped[float | None] = mapped_column(Float, nullable=True)
    horizon_days: Mapped[int] = mapped_column(Integer, nullable=False)


class TelegramMessage(Base):
    """
    Telegram channel message model for storing monitored channel messages and AI summaries.

    Attributes:
        id: Auto-incrementing primary key
        channel: Telegram channel username or ID (e.g. "mychannel" or "-1001234567890")
        message_id: Telegram message ID (unique per channel)
        text: Original message text (nullable for media-only messages)
        summary: AI-generated summary of the message (nullable)
        symbol: Primary stock/asset ticker extracted by AI (e.g. "AAPL", "BTC", nullable)
        published_at: When the message was posted in Telegram (UTC)
        created_at: When this record was created
    """

    __tablename__ = "telegram_messages"
    __table_args__ = (
        UniqueConstraint("channel", "message_id", name="uq_telegram_messages_channel_message_id"),
        Index("ix_telegram_messages_channel_published_at", "channel", "published_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    channel: Mapped[str] = mapped_column(String, nullable=False, index=True)
    message_id: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str | None] = mapped_column(String, nullable=True)
    summary: Mapped[str | None] = mapped_column(String, nullable=True)
    symbol: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    acted_on: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    published_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class LiveEquity(Base):
    """
    Real broker/vault equity snapshots — one row per (broker, account, UTC day).

    Deliberately NOT stored in portfolio_worth. That table is the paper-bot
    leaderboard: it has a foreign key to bots.name, every bot starts at $10k, and
    no row there pays fees or funding. A real-money curve in the same table would
    need a fake bots row (which calculate_portfolio_worth would then overwrite
    daily with a paper valuation) and would make both curves uninterpretable.

    No foreign key here — a vault is not a bot.

    Attributes:
        broker: Adapter name, e.g. "hyperliquid"
        account_id: Vault or account address the equity belongs to
        date: Midnight UTC — the idempotency key, mirroring PortfolioWorth
        timestamp: Actual snapshot time (UTC)
        equity: Total account value including unrealized PnL
        cash: Free collateral / withdrawable, if the broker reports it
        positions: JSON of broker_symbol -> signed quantity at snapshot time
        bot_weights: JSON string of the LIVETRADE_BOT_WEIGHTS that were live
        is_testnet: Keeps testnet validation runs out of the published curve
    """

    __tablename__ = "live_equity"
    __table_args__ = (
        UniqueConstraint("broker", "account_id", "date", name="uq_live_equity_broker_account_date"),
        Index("ix_live_equity_broker_date", "broker", "date"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    broker: Mapped[str] = mapped_column(String, nullable=False, index=True)
    account_id: Mapped[str] = mapped_column(String, nullable=False)
    date: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    timestamp: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    equity: Mapped[float] = mapped_column(Float, nullable=False)
    cash: Mapped[float | None] = mapped_column(Float, nullable=True)
    positions: Mapped[dict | None] = mapped_column(MutableDict.as_mutable(JSON), nullable=True)
    bot_weights: Mapped[str | None] = mapped_column(String, nullable=True)
    is_testnet: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class ManualPortfolio(Base):
    """
    Virtual portfolio state for manual rebalance / notification copiers.

    Tracks the assumed cash and holdings for a manual account (e.g. Robinhood/Schwab)
    where trades are signaled via Telegram and assumed executed by the user.
    """

    __tablename__ = "manual_portfolio"

    name: Mapped[str] = mapped_column(String, primary_key=True)
    cash: Mapped[float] = mapped_column(Float, nullable=False)
    positions: Mapped[dict] = mapped_column(MutableDict.as_mutable(JSON), nullable=False, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow_naive, nullable=False)


class Inst13fFiling(Base):
    """
    SEC Form 13F filing metadata.

    Captures quarterly institutional investment manager filings from SEC EDGAR.
    Keyed by SEC acceptance time (`filed_at`), not period end, to prevent
    look-ahead bias in backtests and live execution.
    """

    __tablename__ = "inst13f_filings"
    __table_args__ = (
        UniqueConstraint("accession", name="uq_inst13f_filings_accession"),
        Index("ix_inst13f_filings_cik_period", "cik", "period_end"),
        Index("ix_inst13f_filings_filed_at", "filed_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    accession: Mapped[str] = mapped_column(String, nullable=False)
    cik: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    filer_name: Mapped[str] = mapped_column(String, nullable=False)
    period_end: Mapped[date] = mapped_column(Date, nullable=False)
    filed_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    is_amendment: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class Inst13fHolding(Base):
    """
    Individual holding line items from Form 13F INFOTABLE.

    Values are normalized to dollars ($ USD), handling the SEC's 2023
    value unit change (thousands to dollars).
    """

    __tablename__ = "inst13f_holdings"
    __table_args__ = (
        Index("ix_inst13f_holdings_accession", "accession"),
        Index("ix_inst13f_holdings_cusip", "cusip"),
        Index("ix_inst13f_holdings_ticker", "ticker"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    accession: Mapped[str] = mapped_column(String, nullable=False)
    cusip: Mapped[str] = mapped_column(String, nullable=False)
    ticker: Mapped[str | None] = mapped_column(String, nullable=True)
    value_usd: Mapped[float] = mapped_column(Float, nullable=False)
    shares: Mapped[float] = mapped_column(Float, nullable=False)
    put_call: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class CusipMap(Base):
    """
    Mapping table from CUSIP to ticker symbol.

    Populated from OpenFIGI or other mapping sources.
    Unresolved CUSIPs have ticker NULL to avoid repeated failed queries.
    """

    __tablename__ = "cusip_map"

    cusip: Mapped[str] = mapped_column(String, primary_key=True)
    ticker: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    source: Mapped[str | None] = mapped_column(String, nullable=True)
    mapped_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow_naive)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


def _migrate_schema() -> None:
    """
    Apply incremental column additions that create_all cannot handle on existing tables.
    Each statement is idempotent (IF NOT EXISTS), safe to run on every startup.

    NOTE: brand-new tables need nothing here — create_all() creates them. Only
    new *columns* on *existing* tables belong below.
    """
    with engine.connect() as conn:
        conn.execute(text("ALTER TABLE stock_news ADD COLUMN IF NOT EXISTS acted_on BOOLEAN NOT NULL DEFAULT FALSE"))
        # BacktestResult new metrics
        conn.execute(text("ALTER TABLE backtest_results ADD COLUMN IF NOT EXISTS sortino_ratio FLOAT"))
        conn.execute(text("ALTER TABLE backtest_results ADD COLUMN IF NOT EXISTS calmar_ratio FLOAT"))
        conn.execute(text("ALTER TABLE backtest_results ADD COLUMN IF NOT EXISTS win_rate FLOAT"))
        conn.execute(text("ALTER TABLE backtest_results ADD COLUMN IF NOT EXISTS volatility FLOAT"))
        # Duplicate of uq_option_quotes_contract_snapshot's own index (see OptionQuote).
        conn.execute(text("DROP INDEX IF EXISTS ix_option_quotes_contract_snapshot"))
        conn.execute(text("ALTER TABLE trades ADD COLUMN IF NOT EXISTS action VARCHAR"))

        # historic_data.interval: add the column, infer it for pre-existing rows,
        # and widen the primary key. Guarded on the PK still being the 2-column
        # form, so this is a no-op on an already-migrated or freshly-created DB.
        #
        # The interval of a legacy row is inferred from the smallest gap to an
        # adjacent bar of the same symbol. Time-of-day does NOT work: many daily
        # bars are stamped at session open rather than midnight.
        conn.execute(text("ALTER TABLE historic_data ADD COLUMN IF NOT EXISTS interval VARCHAR"))
        conn.execute(
            text("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conrelid = 'historic_data'::regclass AND contype = 'p'
                  AND pg_get_constraintdef(oid) = 'PRIMARY KEY (symbol, "timestamp")'
            ) THEN
                WITH g AS (
                    SELECT symbol, timestamp,
                           EXTRACT(EPOCH FROM (timestamp - lag(timestamp) OVER w))::bigint AS prev_gap,
                           EXTRACT(EPOCH FROM (lead(timestamp) OVER w - timestamp))::bigint AS next_gap
                    FROM historic_data
                    WINDOW w AS (PARTITION BY symbol ORDER BY timestamp)
                ), c AS (
                    SELECT symbol, timestamp,
                           LEAST(COALESCE(prev_gap, 999999999),
                                 COALESCE(next_gap, 999999999)) AS min_gap
                    FROM g
                )
                UPDATE historic_data h SET interval = CASE
                        WHEN c.min_gap <= 300 THEN '1m'
                        ELSE '1d'
                    END
                FROM c WHERE h.symbol = c.symbol AND h.timestamp = c.timestamp;

                ALTER TABLE historic_data ALTER COLUMN interval SET NOT NULL;
                ALTER TABLE historic_data DROP CONSTRAINT historic_data_pkey;
                ALTER TABLE historic_data ADD PRIMARY KEY (symbol, interval, timestamp);
            END IF;
        END $$;
        """)
        )
        conn.commit()


def _sync_missing_columns(bind) -> list[str]:
    """
    Add every model column missing from an existing table, rendered by the
    dialect's DDL compiler from the model itself. create_all() only creates
    missing TABLES; with this, a new nullable column (or one with a
    server_default) syncs on boot without a hand-written ALTER TABLE. Returns
    the "table.column" names added; failures are logged, not raised.
    """
    inspector = sa_inspect(bind)
    existing = set(inspector.get_table_names())
    added = []
    for table in Base.metadata.sorted_tables:
        if table.name not in existing:
            continue  # a new table: create_all made it complete
        present = {c["name"] for c in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in present:
                continue
            ddl = CreateColumn(column).compile(dialect=bind.dialect)
            try:
                with bind.begin() as conn:
                    conn.exec_driver_sql(f'ALTER TABLE "{table.name}" ADD COLUMN {ddl}')
                added.append(f"{table.name}.{column.name}")
                logger.info("schema sync: added %s.%s", table.name, column.name)
            except Exception as exc:
                logger.error("schema sync: adding %s.%s failed: %s", table.name, column.name, exc)
    return added


_schema_initialized = False


def init_db(force: bool = False) -> None:
    """
    Initialize database tables and run schema migrations.

    Memoized per process. `Bot.__init__` calls this on every instantiation, which
    was fine when a process built one bot but is not once a single run builds many
    (the user-strategy runner, or a web process): `create_all` costs a reflection
    round-trip and `_migrate_schema` issues real ALTER TABLE statements every time.
    Both are idempotent, so repeating them is waste rather than damage — but it is
    waste proportional to the number of bots.

    The module-level `engine` never changes within a process, so one successful run
    is always enough. Pass force=True to re-run anyway.
    """
    global _schema_initialized
    if _schema_initialized and not force:
        return
    Base.metadata.create_all(engine)
    _migrate_schema()
    _sync_missing_columns(engine)
    # Set only on success, so a failed first attempt (e.g. Postgres not up yet)
    # does not mark the schema done and let the next call skip it silently.
    _schema_initialized = True


@contextmanager
def get_db_session() -> Generator[Session, None, None]:
    """
    Simple context manager for database sessions.

    Ensures proper session cleanup and rollback on exceptions.
    NOTE: We intentionally avoid internal retry loops here because a
    @contextmanager generator must yield exactly once; retry logic is
    better handled at call sites if needed.

    Usage:
        with get_db_session() as session:
            # Use session here
            session.query(Bot).all()
    """
    session: Session | None = None
    try:
        session = SessionLocal()
        yield session
        session.commit()
    except Exception as e:
        if session:
            with suppress(Exception):
                session.rollback()
        logger.error(f"Unexpected error in database session: {type(e).__name__}: {e}")
        raise
    finally:
        if session:
            with suppress(Exception):
                session.close()


# -----------------------------------------------------------------------------
# TS151 Strategy Models (PLAN-ts151.md S0)
# -----------------------------------------------------------------------------


class SecFundamental(Base):
    """SEC XBRL fundamental data facts for S&P constituents.

    Composite primary key: (cik, tag, unit, period_end, duration_days, filed, form).

    `duration_days` is 0 for instant facts (equity, assets, shares) and end - start for flow facts.
    It must be in the key: a Q3 10-Q reports both the 3-month and the 9-month (year-to-date)
    revenue/EPS ending on the same date, and a 10-K the annual figure. Without it those collide
    (a Postgres upsert aborts on the batch) or overwrite each other.
    """

    __tablename__ = "ts151_sec_fundamentals"

    cik: Mapped[int] = mapped_column(Integer, primary_key=True)
    tag: Mapped[str] = mapped_column(String, primary_key=True)
    unit: Mapped[str] = mapped_column(String, primary_key=True)
    period_end: Mapped[date] = mapped_column(Date, primary_key=True)
    duration_days: Mapped[int] = mapped_column(Integer, primary_key=True, default=0, server_default="0")
    filed: Mapped[date] = mapped_column(Date, primary_key=True, index=True)
    form: Mapped[str] = mapped_column(String, primary_key=True)

    ticker: Mapped[str] = mapped_column(String, index=True, nullable=False)
    value: Mapped[float] = mapped_column(Float, nullable=False)
    fy: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fp: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class CotPosition(Base):
    """CFTC Commitments of Traders (COT) legacy futures positions.

    Composite primary key: (market_code, report_date).
    """

    __tablename__ = "ts151_cot_positions"

    market_code: Mapped[str] = mapped_column(String, primary_key=True)
    report_date: Mapped[date] = mapped_column(Date, primary_key=True)

    market_name: Mapped[str] = mapped_column(String, nullable=False)
    open_interest: Mapped[float] = mapped_column(Float, nullable=False)
    comm_long: Mapped[float] = mapped_column(Float, nullable=False)
    comm_short: Mapped[float] = mapped_column(Float, nullable=False)
    noncomm_long: Mapped[float] = mapped_column(Float, nullable=False)
    noncomm_short: Mapped[float] = mapped_column(Float, nullable=False)
    nonrep_long: Mapped[float] = mapped_column(Float, nullable=False)
    nonrep_short: Mapped[float] = mapped_column(Float, nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class MergerEvent(Base):
    """EDGAR merger and tender offer filing announcements.

    Primary key: accession number.
    """

    __tablename__ = "ts151_merger_events"

    accession: Mapped[str] = mapped_column(String, primary_key=True)
    cik: Mapped[int] = mapped_column(Integer, nullable=False)
    ticker: Mapped[str | None] = mapped_column(String, index=True, nullable=True)
    company_name: Mapped[str] = mapped_column(String, nullable=False)
    form: Mapped[str] = mapped_column(String, nullable=False)
    filed_at: Mapped[datetime] = mapped_column(DateTime, index=True, nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class PerpFunding(Base):
    """Hourly funding of a Hyperliquid equity perp (utils/perp_data.py). Positive: longs pay shorts."""

    __tablename__ = "perp_funding"

    coin: Mapped[str] = mapped_column(String, primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime, primary_key=True)  # naive UTC
    funding_rate: Mapped[float] = mapped_column(Float, nullable=False)  # per hour, not annualised
    premium: Mapped[float] = mapped_column(Float, nullable=False)  # perp vs oracle, as a fraction


class PerpCandle(Base):
    """Perp OHLCV bars. The API keeps only the newest 5000 bars per interval, so they are stored."""

    __tablename__ = "perp_candles"

    coin: Mapped[str] = mapped_column(String, primary_key=True)
    interval: Mapped[str] = mapped_column(String, primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime, primary_key=True)  # bar OPEN, naive UTC
    open: Mapped[float] = mapped_column(Float, nullable=False)
    high: Mapped[float] = mapped_column(Float, nullable=False)
    low: Mapped[float] = mapped_column(Float, nullable=False)
    close: Mapped[float] = mapped_column(Float, nullable=False)
    volume: Mapped[float] = mapped_column(Float, nullable=False)  # in shares


# -----------------------------------------------------------------------------
# Satellite Signal Models (PLAN-satellite.md A1)
# -----------------------------------------------------------------------------


class SatelliteObservation(Base):
    """Point-in-time satellite/weather observation with revision history (utils/satellite/store.py).

    A changed value for the same (source, region, variable, obs_date) is stored
    as a new row with its own arrival_date, never overwritten, so backtests and
    point-in-time reads only see revisions with arrival_date <= as_of.
    """

    __tablename__ = "satellite_observations"
    __table_args__ = (
        UniqueConstraint(
            "source",
            "region",
            "variable",
            "obs_date",
            "arrival_date",
            name="uq_satellite_observations_key",
        ),
        Index(
            "ix_satellite_observations_lookup",
            "source",
            "region",
            "variable",
            "obs_date",
            "arrival_date",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String, nullable=False)
    region: Mapped[str] = mapped_column(String, nullable=False)
    variable: Mapped[str] = mapped_column(String, nullable=False)
    obs_date: Mapped[date] = mapped_column(Date, nullable=False)
    value: Mapped[float] = mapped_column(Float, nullable=False)
    arrival_date: Mapped[date] = mapped_column(Date, nullable=False)
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=_utcnow_naive)


class SignalForecast(Base):
    """Recorded satellite signal forecast and its later scored outcome (utils/satellite/store.py).

    position is a JSON dict of intended symbol weights (nullable). outcome and
    scored_on stay NULL until the target period settles and score_forecast() runs.
    """

    __tablename__ = "signal_forecasts"
    __table_args__ = (
        UniqueConstraint(
            "idea",
            "target_period",
            "made_on",
            name="uq_signal_forecasts_key",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    idea: Mapped[str] = mapped_column(String, nullable=False, index=True)
    made_on: Mapped[date] = mapped_column(Date, nullable=False)
    target_period: Mapped[str] = mapped_column(String, nullable=False)
    prediction: Mapped[float] = mapped_column(Float, nullable=False)
    baseline: Mapped[float] = mapped_column(Float, nullable=False)
    position: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    data_through: Mapped[date] = mapped_column(Date, nullable=False)
    outcome: Mapped[float | None] = mapped_column(Float, nullable=True)
    scored_on: Mapped[date | None] = mapped_column(Date, nullable=True)
