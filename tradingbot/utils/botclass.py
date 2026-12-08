"""
Base Bot class for trading bot implementations.

This module provides the core Bot class that all trading bots inherit from.
It handles data fetching, trading operations, portfolio management, and database
interactions. Subclasses should implement either decisionFunction() for simple
strategies or makeOneIteration() for more complex logic.

Key Features:
- Automatic data fetching from Yahoo Finance with database caching
- Technical analysis indicator calculation
- Portfolio management (buy/sell/rebalance)
- Trade logging and run history
- Hyperparameter tuning and backtesting utilities

Example:
    class MyBot(Bot):
        def __init__(self):
            super().__init__("MyBot", "QQQ", interval="1m", period="1d")

        def decisionFunction(self, row):
            if row["momentum_rsi"] < 30:
                return 1  # Buy
            elif row["momentum_rsi"] > 70:
                return -1  # Sell
            return 0  # Hold
"""

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, ClassVar

import pandas as pd

from . import options, splits
from .bot_repository import BotRepository
from .config import setup_logging
from .data_service import DataService
from .db import RunLog, get_db_session, init_db
from .portfolio_manager import PortfolioManager
from .weights import (
    WEIGHT_SUM_TOLERANCE,
    gross_weight,
    normalize_weights,
    positive_weight_sum,
    require_normalized,
)

logger = logging.getLogger(__name__)

# Below this many units a holding is float residue, not a position. Matches the
# zero-holding cutoff in PortfolioManager.sell.
DUST_QTY = 1e-6


@dataclass(frozen=True)
class BotSnapshot:
    """A bot's `bots` row as plain data, read at one moment. Writing to it persists nothing."""

    name: str
    portfolio: dict


class Bot:
    """
    Base class for trading bots.

    Provides common functionality for data fetching, trading operations,
    portfolio management, and database interactions.

    Data Caching:
    - Each Bot instance has its own DataService instance with per-instance caching.
    - For cross-run data reuse (e.g., hyperparameter tuning), data is persisted
      to the database when saveToDB=True. Subsequent fetches check the database
      first and only call yfinance if data is missing or stale.
    - Best practice: Use saveToDB=True for historical backtests to enable efficient
      data reuse across multiple runs or parameter combinations.

    Subclasses should implement either:
    - decisionFunction(row) -> int: Returns -1 (sell), 0 (hold), or 1 (buy)
    - makeOneIteration() -> int: Custom iteration logic
    """

    # Optional class attribute: subclasses can define their hyperparameter search space.
    # ClassVar because subclasses declare it as a class attribute, never per-instance.
    # Without ClassVar here mypy reads this as an instance variable and rejects every
    # subclass's `param_grid: ClassVar[dict] = {...}` with "cannot override instance
    # variable with class variable" — 11 such errors across the bot layer.
    param_grid: ClassVar[dict[str, list[Any]] | None] = None

    # If True, symbols held but absent from self.tickers are sold to cash on the
    # multi-ticker path. Default False because KronosTraderBot rebuilds its
    # universe from the predictions table on every run, so a single day's gap
    # would otherwise liquidate and re-enter the whole book.
    LIQUIDATE_UNTRACKED: bool = False

    # Short selling controls (PLAN.md S1b). Off by default; opted-in bots set
    # ALLOW_SHORT = True to enable negative target weights and short positions.
    ALLOW_SHORT: ClassVar[bool] = False
    MAX_GROSS: ClassVar[float] = 1.0
    SHORTABLE: ClassVar[set[str] | list[str] | tuple[str, ...] | None] = None
    CARRY_ACCRUAL: ClassVar[bool] = False

    # Optional override for the history backtest_bot fetches. None means "use
    # _get_backtest_period(interval)", which is right for strategies whose signal
    # needs a handful of bars. A strategy whose LOOKBACK approaches that default
    # must set this or it backtests on nothing: _get_backtest_period("1d") is
    # "1y", so a 12-month momentum signal has zero usable bars after warmup and
    # the backtest reports a confident number computed from almost no data.
    BACKTEST_PERIOD: ClassVar[str | None] = None

    # Paper options, off by default. True / "call" / "put" makes every buy()/sell()
    # that does not pass option= explicitly trade a contract on the named symbol
    # instead of the symbol itself — so a single-symbol decisionFunction bot
    # switches to calls with this one line. Contract choice, expiry and rolling
    # are the framework's job (utils/options.py); bots only ever name the
    # underlying. Paper only: the live copier drops option holdings.
    USE_OPTIONS: ClassVar[bool | str] = False
    OPTION_TARGET_DTE: ClassVar[int] = 30  # buy the first expiry at least this far out
    # Roll a held LONG contract with this few days left; None never rolls.
    # Underlyings with short legs (spreads, condors) are never auto-rolled.
    OPTION_ROLL_DTE: ClassVar[int | None] = 7
    OPTION_TARGET_DELTA: ClassVar[float | None] = None  # None = strike nearest spot
    # How an expired ITM contract settles: "cash" at intrinsic value, or
    # "physical" into shares at the strike (a short put is assigned stock, a
    # short call delivers it) — the wheel needs the latter.
    OPTION_SETTLEMENT: ClassVar[str] = "cash"

    # Starting cash, used only when the bot's row is first created. Option
    # strategies need more than $10k for whole-contract sizing to be sane
    # (one 70-delta AAPL LEAP is ~$6k); returns and alpha are scale-free.
    INITIAL_CAPITAL: ClassVar[float] = 10_000.0

    # Share of self.tickers that must load for a targetWeights run to trade.
    # 1.0 (the default) refuses any partial universe, which is right for a
    # handful of ETFs where one missing leg changes the whole book. A
    # ~100-stock cross-sectional bot would otherwise stall on every single
    # yfinance hiccup or delisting, so it may lower this: the missing tickers
    # then sit out the run and any position held in them is PINNED at its
    # current weight — a data outage must never read as a sell signal.
    MIN_UNIVERSE_COVERAGE: ClassVar[float] = 1.0
    # False skips the ~85 TA indicators on the live targetWeights path (OHLCV only)
    LIVE_NEEDS_TA: ClassVar[bool] = True

    def __init__(
        self,
        name: str,
        symbol: str | None = None,
        tickers: list[str] | None = None,
        interval: str = "1m",
        period: str = "1d",
        benchmark_tickers: list[str] | None = None,
        **kwargs,
    ):
        """
        Initialize a trading bot.

        Args:
            name: Unique name for the bot (used for database identification)
            symbol: Trading symbol (e.g., "EURUSD=X", "^XAU", "QQQ")
                    Optional for multi-asset bots that override makeOneIteration()
            tickers: List of trading symbols for multi-ticker strategies.
                     If provided, symbol is ignored and set to None.
                     e.g. tickers=["SPY", "QQQ", "GLD"]
            interval: Data interval (e.g., "1m", "5m", "1h", "1d") - default: "1m"
            period: Data period (e.g., "1d", "5d", "1mo", "1y") - default: "1d"
            benchmark_tickers: Subset of `tickers` that is loaded for data but
                     NEVER traded, and excluded from the equal-weight divisor.
                     For strategies that need a relative-strength baseline (e.g.
                     GoldenButterflyMomBot carries SPY for its RRG computation).
                     Without this, such a bot's capital is divided by a count
                     that includes an asset it can never hold, permanently
                     stranding that share in cash.
            **kwargs: Arbitrary hyperparameters that will be stored in self.params
                     and can be accessed by subclasses for flexible parameterization
        """
        setup_logging()
        self.bot_name = name  # Store name separately to avoid DetachedInstanceError

        # Resolve the universe BEFORE touching the database: a misconfigured bot
        # must fail without first materialising a $10k row in `bots`.
        if tickers is not None:
            # Guard: accept a bare string as a single-element list
            if isinstance(tickers, str):
                tickers = [tickers]
            # Dedupe: a repeated ticker would both inflate the divisor and get
            # traded twice.
            self.tickers: list[str] = list(dict.fromkeys(tickers))
            self.symbol: str | None = None
        elif symbol is not None:
            self.tickers = [symbol]
            self.symbol = symbol
        else:
            self.tickers = []
            self.symbol = None

        if isinstance(benchmark_tickers, str):
            benchmark_tickers = [benchmark_tickers]
        self.benchmark_tickers: list[str] = list(dict.fromkeys(benchmark_tickers or []))

        unknown = [t for t in self.benchmark_tickers if t not in self.tickers]
        if unknown:
            raise ValueError(
                f"{name}: benchmark_tickers {unknown} are not in tickers {self.tickers}. "
                "A benchmark must also be listed in tickers, or its data is never fetched."
            )
        if self.tickers and not self.tradeable_tickers:
            raise ValueError(f"{name}: every ticker is a benchmark — nothing left to trade.")
        if self.USE_OPTIONS and (len(self.tickers) > 1 or type(self).targetWeights is not Bot.targetWeights):
            # The multi-ticker and targetWeights paths size through weight-based
            # rebalancePortfolio, which cannot target contracts. Refuse rather
            # than silently trade the stock the bot asked not to hold.
            raise ValueError(f"{name}: USE_OPTIONS supports single-symbol bots and direct buy()/sell() only.")

        init_db()  # Ensure database is initialized before first access
        self._bot_repository = BotRepository  # staticmethod namespace, never instantiated
        # Registers the bot's own row on first run. Nothing ORM is kept: dbBot
        # reads a fresh snapshot on every access.
        self._bot_repository.create_or_get_bot(name, initial_usd=self.INITIAL_CAPITAL)
        self.interval = interval
        self.period = period

        # Store hyperparameters in a dictionary for flexible access
        self.params = kwargs.copy() if kwargs else {}

        # Initialize services
        self._data_service = DataService()
        self._portfolio_manager = PortfolioManager(
            bot_name=self.bot_name,
            data_service=self._data_service,
            bot_repository=self._bot_repository,
        )

        # Maintain backward compatibility for data caching
        self.data: pd.DataFrame | None = None
        self.datas: dict[str, pd.DataFrame | None] = {}  # per-ticker cache for multi-ticker bots
        self.datasettings: tuple[str | None, str | None] = (None, None)

    @property
    def tradeable_tickers(self) -> list[str]:
        """
        Tickers this bot may actually hold: self.tickers minus benchmark_tickers.

        Benchmarks are fetched into self.datas (a strategy may need one as a
        relative-strength baseline) but are excluded from the equal-weight
        divisor and are never bought or sold. Defaults to self.tickers, so bots
        that declare no benchmarks are unaffected.

        Written defensively because tests stub out Bot.__init__ entirely and
        backtest_bot() accepts arbitrary instances. It is also called from
        __init__ during validation, before the attributes are guaranteed set.
        """
        benchmarks = set(getattr(self, "benchmark_tickers", ()) or ())
        return [t for t in getattr(self, "tickers", ()) if t not in benchmarks]

    @property
    def backtest_type(self) -> str:
        """
        Classify the bot's backtesting mode.

        Note this counts self.tickers, NOT tradeable_tickers: a bot with one
        tradeable ticker plus a benchmark must still take the multi-ticker path,
        because the single-asset path fetches only self.symbol (None for a
        tickers= bot) and would never load the benchmark's data.

        Precedence is targetWeights > decisionFunction > makeOneIteration, and it
        is deliberate: targetWeights is strictly more expressive than a -1/0/1
        signal, so a bot defining both is one whose weights function calls its
        own decisionFunction as a helper. Ticker count does not enter into it —
        a single-ticker targetWeights bot is legal, because sizing a lone
        position between 0 and 1 is a strategy in its own right.

        Returns:
            "target_weights" — targetWeights overridden (any ticker count)   → backtestable
            "single_asset"  — decisionFunction overridden + single ticker  → backtestable
            "multi_asset"   — decisionFunction overridden + multiple tickers → backtestable
            "event_driven"  — only makeOneIteration overridden              → NOT backtestable
            "unknown"       — neither method overridden                      → NOT backtestable
        """
        has_tw = type(self).targetWeights is not Bot.targetWeights
        has_df = type(self).decisionFunction is not Bot.decisionFunction
        has_moi = type(self).makeOneIteration is not Bot.makeOneIteration
        if has_tw:
            return "target_weights"
        if has_df and len(self.tickers) > 1:
            return "multi_asset"
        if has_df and len(self.tickers) == 1:
            return "single_asset"
        if has_moi:
            return "event_driven"
        return "unknown"

    @property
    def can_backtest(self) -> bool:
        """
        True if this bot can be backtested with local_backtest() / local_optimize().

        Only data-driven bots that implement decisionFunction() or targetWeights()
        are backtestable. Event-driven bots (makeOneIteration only) must use run()
        for live execution.
        """
        return self.backtest_type in ("single_asset", "multi_asset", "target_weights")

    def _assert_backtestable(self) -> None:
        """Raise a clear error if this bot is not backtestable."""
        if not self.can_backtest:
            raise NotImplementedError(
                f"{self.__class__.__name__} is not backtestable "
                f"(backtest_type='{self.backtest_type}'). "
                "Only data-driven bots that implement decisionFunction() or "
                "targetWeights() support local_backtest() / local_optimize(). "
                "Use bot.run() for live execution."
            )

    # Data fetching methods - delegate to DataService
    def _parsePeriodToDateRange(self, period: str) -> tuple[pd.Timestamp, pd.Timestamp]:
        """
        Convert yfinance period string to start and end datetime range.

        Args:
            period: Period string (e.g., "1d", "5d", "1mo", "1y", "ytd", "max")

        Returns:
            Tuple of (start_date, end_date) in UTC timezone-aware timestamps
        """
        from .helpers import parse_period_to_date_range

        return parse_period_to_date_range(period)

    def getDataFromDB(
        self,
        symbol: str,
        start_date: pd.Timestamp | None = None,
        end_date: pd.Timestamp | None = None,
        interval: str | None = None,
    ) -> pd.DataFrame:
        """
        Load data from database for a symbol.

        Args:
            symbol: Trading symbol to query
            start_date: Optional start date (timezone-aware UTC)
            end_date: Optional end date (timezone-aware UTC)
            interval: Bar size to read; defaults to this bot's own interval.
                      Rows stored at other bar sizes are never returned.

        Returns:
            DataFrame with columns: symbol, timestamp, open, high, low, close, volume
            Empty DataFrame if no data found
        """
        # Keyword args, not positional: get_data_from_db takes `interval` second,
        # so a positional call would silently pass start_date as the interval.
        return self._data_service.get_data_from_db(
            symbol=symbol,
            interval=interval or self.interval,
            start_date=start_date,
            end_date=end_date,
        )

    def getYFData(
        self,
        symbol: str | None = None,
        interval: str = "1m",
        period: str = "1d",
        saveToDB: bool = False,
    ) -> pd.DataFrame:
        """
        Fetch market data from Yahoo Finance, checking database first.

        Args:
            symbol: Trading symbol (defaults to self.symbol)
            interval: Data interval (e.g., "1m", "5m", "1h", "1d")
            period: Data period (e.g., "1d", "5d", "1mo", "1y")
            saveToDB: Whether to save fetched data to database

        Returns:
            DataFrame with columns: symbol, timestamp, open, high, low, close, volume
        """
        is_primary = False
        if not symbol:
            if self.symbol is None:
                raise ValueError("symbol parameter is required when self.symbol is None (multi-asset bot)")
            symbol = self.symbol
            is_primary = True
        elif symbol == self.symbol:
            is_primary = True

        data = self._data_service.get_yf_data(
            symbol=symbol,
            interval=interval,
            period=period,
            save_to_db=saveToDB,
            use_cache=True,
        )

        # Update cache for backward compatibility: only if it's the primary symbol
        # or it's a single-ticker bot.
        if (is_primary or len(self.tickers) <= 1) and (interval, period) == self.datasettings:
            self.data = data

        return data

    def getYFDataWithTA(
        self,
        symbol: str | None = None,
        interval: str = "1m",
        period: str = "1d",
        saveToDB: bool = False,
        features: list[str] | None = None,
    ) -> pd.DataFrame:
        """
        Fetch market data with technical analysis indicators.

        Data fetching strategy:
        - Checks database first for existing data
        - Only fetches from yfinance if data is missing or stale
        - If saveToDB=True, saves fetched data to database for future reuse

        Note: For repeated backtests or hyperparameter tuning, set saveToDB=True
        to enable efficient data reuse.

        Args:
            symbol: Trading symbol (defaults to self.symbol)
            interval: Data interval (e.g., "1m", "5m", "1h", "1d")
            period: Data period (e.g., "1d", "5d", "1mo", "1y")
            saveToDB: Whether to save fetched data to database. Set to True for
                     historical backtests to enable data reuse.
            features: Optional list of specific TA indicator column names to keep.
                      If provided, drops other TA columns to save memory.

        Returns:
            DataFrame with market data and technical analysis features
        """
        is_primary = False
        if not symbol:
            if self.symbol is None:
                raise ValueError("symbol parameter is required when self.symbol is None (multi-asset bot)")
            symbol = self.symbol
            is_primary = True
        elif symbol == self.symbol:
            is_primary = True

        data = self._data_service.get_yf_data_with_ta(
            symbol=symbol,
            interval=interval,
            period=period,
            save_to_db=saveToDB,
            features=features,
        )

        # Update cache for backward compatibility: only if it's the primary symbol
        # or it's a single-ticker bot.
        if (is_primary or len(self.tickers) <= 1) and (interval, period) == self.datasettings:
            self.data = data

        return data

    def getYFDataMultiple(
        self,
        symbols: list[str],
        interval: str = "1d",
        period: str = "3mo",
        saveToDB: bool = True,
    ) -> pd.DataFrame:
        """
        Fetch market data for multiple symbols efficiently, checking database first.

        Args:
            symbols: List of trading symbols to fetch
            interval: Data interval (e.g., "1m", "5m", "1h", "1d")
            period: Data period (e.g., "1d", "5d", "1mo", "3mo", "1y")
            saveToDB: Whether to save fetched data to database for each symbol

        Returns:
            DataFrame with columns: symbol, timestamp, open, high, low, close, volume
            Combined data from all symbols in long format
        """
        return self._data_service.get_yf_data_multiple(
            symbols=symbols,
            interval=interval,
            period=period,
            save_to_db=saveToDB,
        )

    def convertToWideFormat(
        self,
        data_long: pd.DataFrame,
        value_column: str = "close",
        fill_method: str = "both",
    ) -> pd.DataFrame:
        """
        Convert long-format DataFrame to wide format for portfolio optimization.

        Args:
            data_long: DataFrame in long format with columns: symbol, timestamp, open, high, low, close, volume
            value_column: Column name to use as values (default: "close")
            fill_method: How to handle missing values - "forward", "backward", "both", or None

        Returns:
            DataFrame with timestamp as index, symbols as columns, and specified value column as values
        """
        return self._data_service.convert_to_wide_format(
            data_long=data_long,
            value_column=value_column,
            fill_method=fill_method,
        )

    def addPdDFToDb(self, df: pd.DataFrame, interval: str | None = None) -> None:
        """
        Add DataFrame rows to database, skipping duplicates.

        Only inserts rows newer than the latest stored for this (symbol, interval).

        Args:
            df: DataFrame with columns: symbol, timestamp, open, high, low, close, volume
            interval: Bar size these rows were fetched at; defaults to this bot's
                      own interval. Filing rows under the wrong bar size corrupts
                      every later read (see HistoricData's docstring).
        """
        self._data_service.add_pd_df_to_db(df, interval=interval or self.interval)

    def getLatestPrice(self, symbol: str) -> float:
        """
        Get the latest price for a symbol, using TTL cache and checking DB first.

        Args:
            symbol: Trading symbol to get price for

        Returns:
            Latest price as float

        Raises:
            ValueError: If no price data is available
        """
        # Pass the per-ticker cache if available, else fallback to self.data
        cached = self.datas.get(symbol, self.data)
        return self._data_service.get_latest_price(symbol, cached_data=cached)

    def getLatestPricesBatch(self, symbols: list[str]) -> dict[str, float]:
        """
        Get latest prices for multiple symbols in a single DB query.

        Args:
            symbols: List of trading symbols to get prices for

        Returns:
            Dictionary mapping symbol to latest price
        """
        return self._data_service.get_latest_prices_batch(symbols)

    # Portfolio management methods - delegate to PortfolioManager
    def _option_mode(self, option: bool | str | None) -> bool | str | None:
        return option if option is not None else getattr(self, "USE_OPTIONS", False)

    def buy(
        self,
        symbol: str,
        quantity_usd: float = -1,
        option: bool | str | None = None,
        *,
        delta: float | None = None,
        dte: int | None = None,
    ) -> None:
        """
        Buy a quantity of the specified symbol.

        Args:
            symbol: Trading symbol to buy
            quantity_usd: Amount in USD to spend (-1 means use all available cash)
            option: True / "call" / "put" buys a ~OPTION_TARGET_DTE-day at-the-money
                contract on `symbol` instead of the symbol itself. None uses the
                class's USE_OPTIONS (default False: plain stock).
            delta: Option strike by delta (0.70 = a 70-delta call) instead of
                ATM. Defaults to OPTION_TARGET_DELTA.
            dte: Minimum days to expiry. Defaults to OPTION_TARGET_DTE.
        """
        # Use per-ticker cache if available
        cached = self.datas.get(symbol, self.data)
        self._portfolio_manager.buy(
            symbol,
            quantity_usd=quantity_usd,
            cached_data=cached,
            option=self._option_mode(option),
            target_dte=dte if dte is not None else getattr(self, "OPTION_TARGET_DTE", 30),
            target_delta=delta if delta is not None else getattr(self, "OPTION_TARGET_DELTA", None),
        )

    def sell(self, symbol: str, quantity_usd: float = -1, option: bool | str | None = None) -> None:
        """
        Sell a quantity of the specified symbol.

        Args:
            symbol: Trading symbol to sell
            quantity_usd: Amount in USD to sell (-1 means sell all holdings)
            option: True sells the option contracts held on `symbol` (only
                "call" / "put" to restrict the side). None uses USE_OPTIONS.
        """
        # Use per-ticker cache if available
        cached = self.datas.get(symbol, self.data)
        self._portfolio_manager.sell(
            symbol, quantity_usd=quantity_usd, cached_data=cached, option=self._option_mode(option)
        )

    def short(self, symbol: str, quantity_usd: float = -1) -> None:
        """
        Short a quantity of the specified symbol.

        Args:
            symbol: Trading symbol to short
            quantity_usd: Amount in USD to short (-1 means use available capacity)
        """
        self._portfolio_manager.short(symbol, quantity_usd=quantity_usd)

    def cover(self, symbol: str, quantity_usd: float = -1) -> None:
        """
        Cover a short position in the specified symbol.

        Args:
            symbol: Trading symbol to cover
            quantity_usd: Amount in USD to cover (-1 means cover all short holdings)
        """
        self._portfolio_manager.cover(symbol, quantity_usd=quantity_usd)

    @property
    def dbBot(self) -> BotSnapshot:
        """
        This bot's row, read fresh on every access, as plain data.

        It used to be the ORM row itself, re-fetched after every trade by hand.
        Any row outlives its session and goes stale or detached, and a missed
        re-fetch surfaced later as DetachedInstanceError or as last run's cash.
        Reading on access makes both impossible. Bind it to a local when a
        method needs one consistent view.
        """
        repository = self.__dict__.get("_bot_repository")
        if repository is None:
            # A bot built without a database (RuleBot(attach_db=False)): an
            # AttributeError names the problem, and hasattr() stays False.
            raise AttributeError(f"{type(self).__name__} has no database row (dbBot)")
        portfolio = repository.read_portfolio(self.bot_name)
        if portfolio is None:
            raise LookupError(f"Bot {self.bot_name!r} has no row in `bots`")
        return BotSnapshot(self.bot_name, portfolio)

    def _position_qty(self, symbol: str) -> float:
        """Units held in `symbol` — or, for a USE_OPTIONS bot, in contracts on it."""
        portfolio = self.dbBot.portfolio
        if not getattr(self, "USE_OPTIONS", False):
            return portfolio.get(symbol, 0)
        return sum(portfolio[k] for k in options.held_option_keys(portfolio, symbol))

    # Multi-leg options. Like buy(option=...), the bot names the underlying and
    # the shape; the framework picks the contracts (utils/options.py), prices
    # them, sizes by worst-case loss, and reserves that loss as cash.
    def open_credit_spread(
        self,
        underlying: str,
        side: str,
        short_delta: float = 0.30,
        width: float = 10.0,
        dte: int = 35,
        max_risk_usd: float | None = None,
        view: options.ChainView | None = None,
    ) -> int:
        """
        Sell a vertical credit spread: side="put" / "bull" is a bull put spread
        (short put at short_delta, long put `width` lower), side="call" /
        "bear" a bear call spread. Sized so that total max loss stays within
        max_risk_usd (default: all free cash). Returns the number opened.
        `view` reuses a chain the bot already loaded (options.load_chain).
        """
        right = {"put": "P", "bull": "P", "call": "C", "bear": "C"}.get(side.lower())
        if right is None:
            raise ValueError(f"side={side!r}: use 'put'/'bull' or 'call'/'bear'")
        pick = options.select_vertical(underlying, right, short_delta, width, dte, view=view)
        return self.open_structure(pick, max_risk_usd)

    def open_iron_condor(
        self,
        underlying: str,
        short_delta: float = 0.16,
        width: float = 10.0,
        dte: int = 35,
        max_risk_usd: float | None = None,
        view: options.ChainView | None = None,
        call_delta: float | None = None,
    ) -> int:
        """Sell a put spread and a call spread on one expiry (calls at call_delta if given). Returns the number opened."""
        pick = options.select_iron_condor(underlying, short_delta, width, dte, view=view, call_delta=call_delta)
        return self.open_structure(pick, max_risk_usd)

    def open_structure(self, pick: options.StructurePick, max_risk_usd: float | None = None) -> int:
        """
        Open as many units of any options.select_* pick (butterfly, straddle,
        collar, calendar, diagonal, covered call...) as `max_risk_usd` of
        worst-case loss allows (default: all free cash). Returns units opened.
        """
        units = self._portfolio_manager.open_structure(pick, math.inf if max_risk_usd is None else max_risk_usd)
        return units

    def trade_option_legs(self, legs: list[tuple[str, float]]) -> float:
        """Change several legs (contracts in share-equivalents, or the underlying's shares) atomically."""
        cash = self._portfolio_manager.trade_option_legs(legs)
        return cash

    def close_options(self, underlying: str, include_stock: bool = False) -> float:
        """
        Close every option leg on `underlying` (long and short); include_stock
        also flattens the shares held beside them. Returns net cash.
        """
        cash = self._portfolio_manager.close_options(underlying, include_stock=include_stock)
        return cash

    def delta_hedge(self, underlying: str, band_usd: float, ww: tuple[float, float] | None = None) -> float:
        """Trade shares to bring the options-plus-shares delta back to ~0 beyond `band_usd`.

        ww=(cost_frac, risk_aversion) switches to a Whalley-Wilmott band, rehedged to its edge.
        """
        shares = self._portfolio_manager.delta_hedge(underlying, band_usd, ww=ww)
        return shares

    def option_book(self, underlying: str) -> options.OptionBook:
        """Held options on `underlying`: legs, marks, entry value, P&L, DTE and net greeks."""
        return self._portfolio_manager.option_book(underlying)

    def dividend_threatened_calls(self, book: options.OptionBook) -> list[str]:
        """
        Short ITM calls in `book` likely to be assigned early before the next
        ex-dividend date (time value below the dividend, within
        option_rules.EX_DIVIDEND_CLOSE_BDAYS sessions). Each is logged.
        """
        return options.dividend_threatened_calls(book, options.next_dividend(book.underlying, book.today))

    def portfolio_value(self) -> float:
        """Total book value: cash plus every holding at the latest price (short legs negative)."""
        return self._portfolio_manager.total_value()

    def rebalancePortfolio(self, targetPortfolio: dict[str, float], onlyOver50USD: bool = False) -> None:
        """
        Rebalance portfolio to match target weights.

        Args:
            targetPortfolio: Dictionary mapping symbols to target weights (e.g., {"VWCE": 0.8, "GLD": 0.1, "USD": 0.1})
                           Weights must sum to 1.0 (100%)
            onlyOver50USD: If True, filter out assets with target value <= $50 and redistribute weights equally
                          among remaining assets (default: False)

        Raises:
            ValueError: If weights don't sum to 1.0 (within tolerance)
        """
        if getattr(self, "ALLOW_SHORT", False):
            self._portfolio_manager.rebalance_portfolio(
                targetPortfolio,
                only_over_50_usd=onlyOver50USD,
                allow_short=True,
                max_gross=getattr(self, "MAX_GROSS", 1.0),
                shortable=getattr(self, "SHORTABLE", None),
            )
        else:
            self._portfolio_manager.rebalance_portfolio(targetPortfolio, only_over_50_usd=onlyOver50USD)

    # Decision and execution methods
    def decisionFunction(self, row: pd.Series) -> int:
        """
        Decision function that determines trading action based on market data row.

        **Must be overridden by subclasses** (unless using makeOneIteration() instead).

        This is the preferred approach for most bots. The base class will:
        1. Apply this function to each row in the DataFrame
        2. Average the last N decisions (default: 1)
        3. Execute trades based on the final decision

        Args:
            row: Pandas Series containing:
                - Market data: symbol, timestamp, open, high, low, close, volume
                - Technical indicators: ~150+ indicators (e.g., momentum_rsi, trend_macd, etc.)
                - Access via: row["indicator_name"]

        Returns:
            -1: Sell signal (will sell holdings if any exist)
             0: Hold (no action taken)
             1: Buy signal (will buy if cash available)

        Example:
            def decisionFunction(self, row):
                if row["momentum_rsi"] < 30:
                    return 1  # Oversold, buy
                elif row["momentum_rsi"] > 70:
                    return -1  # Overbought, sell
                return 0  # Hold
        """
        raise NotImplementedError("You need to overwrite the decisionFunction!!!!")

    def targetWeights(self, rows: dict[str, pd.Series]) -> dict[str, float] | None:
        """
        Cross-sectional alternative to decisionFunction: return the target book.

        Override this instead of decisionFunction when the strategy sizes
        positions rather than merely signalling them — vol targeting, risk
        parity, cross-sectional ranking. decisionFunction can only say -1/0/1,
        which the framework turns into equal weights; that is a different
        strategy from "hold each leg at constant ex-ante volatility", and
        expressing the latter used to require makeOneIteration and thereby
        forfeit backtesting entirely.

        Args:
            rows: The current bar for EVERY ticker in self.tickers, benchmarks
                included — cross-sectional strategies need to see the whole
                universe before weighting any of it. For history, read
                self.datas[ticker], which the caller has already truncated to
                bars at or before the current one (so there is no way to peek
                ahead by accident).

        Returns:
            Long-only weights over TRADEABLE tickers, summing to <= 1.0.

            * "USD" must NOT be a key — cash is the residual, derived by the
              framework, so a bot cannot accidentally double-count it.
            * An omitted ticker means weight 0, i.e. a full exit that bypasses
              the no-trade band (the same semantics decisionFunction gives -1).
            * Weights are validated and clamped by _coerce_target_weights(), so
              returning something slightly off is corrected and logged rather
              than silently traded.
            * Returning {} goes fully to cash.
            * Returning None means "no rebalance this bar": the book is left
              exactly as it is, live and in the backtest. This is how a
              weekly strategy runs on daily bars — {} could not express it,
              because an omitted ticker is an exit.

        Example:
            def targetWeights(self, rows):
                longs = [t for t in self.tradeable_tickers
                         if rows[t]["close"] > self.datas[t]["close"].iloc[-200:].mean()]
                return {t: 1.0 / len(longs) for t in longs} if longs else {}
        """
        raise NotImplementedError("You need to overwrite targetWeights!!!!")

    def getLatestDecision(self, data: pd.DataFrame, nrMedianLatest: int = 1) -> int:
        """
        Get the latest trading decision by applying decisionFunction to data.

        Args:
            data: DataFrame with market data
            nrMedianLatest: Number of latest rows to average (default: 1)

        Returns:
            Averaged decision signal (-1, 0, or 1)
        """
        if not isinstance(data, pd.DataFrame):
            raise ValueError("Data must be a pandas DataFrame")
        if len(data) == 0:
            return 0  # No data, hold

        # Work on a copy to avoid mutating the original DataFrame
        data_copy = data.copy()
        data_copy["signal"] = data_copy.apply(self.decisionFunction, axis=1)

        # Ensure we don't try to access more rows than available
        nrMedianLatest = min(nrMedianLatest, len(data_copy))
        if nrMedianLatest <= 0:
            return 0

        # Get the last nrMedianLatest signals and return their mean
        latest_signals = data_copy["signal"].iloc[-nrMedianLatest:]
        return int(latest_signals.mean())

    def carry_rates(self, ts: Any = None) -> dict[str, float]:
        """Annual carry rate per held symbol at timestamp `ts` (e.g. +0.02 for +2%/yr).

        Subclasses opt in via CARRY_ACCRUAL = True and override this method.
        May also include "USD" for interest on collateral/idle cash.
        """
        return {}

    def _accrue_carry(self, now: datetime | None = None) -> float:
        """Credit/debit accrued carry since the bot's last successful run to portfolio['USD']."""
        repository = self.__dict__.get("_bot_repository")
        if repository is None:
            return 0.0

        now_dt = now or datetime.now(UTC).replace(tzinfo=None)
        if now_dt.tzinfo is not None:
            now_dt = now_dt.astimezone(UTC).replace(tzinfo=None)

        last_run = repository.last_successful_run(self.bot_name)
        if last_run is None:
            return 0.0
        if last_run.tzinfo is not None:
            last_run = last_run.astimezone(UTC).replace(tzinfo=None)

        days_elapsed = (now_dt - last_run).total_seconds() / 86400.0
        if days_elapsed <= 0:
            return 0.0

        carry_fn = getattr(self, "carry_rates", None)
        if not callable(carry_fn):
            return 0.0
        rates = carry_fn(now_dt) or {}
        if not rates:
            return 0.0

        portfolio = self.dbBot.portfolio
        total_accrual = 0.0

        for sym, qty in portfolio.items():
            if sym == "USD":
                continue
            holding = float(qty or 0.0)
            if holding != 0.0 and sym in rates:
                try:
                    price = float(self.getLatestPrice(sym))
                except Exception as e:
                    logger.warning("Could not fetch latest price for %s during carry accrual: %s", sym, e)
                    continue
                accrual = holding * price * float(rates[sym]) * (days_elapsed / 365.0)
                total_accrual += accrual
                logger.info(
                    "Accrued carry for %s: holding=%s, price=%.4f, rate=%.4f, days=%.4f -> credit=%.4f USD",
                    sym,
                    holding,
                    price,
                    rates[sym],
                    days_elapsed,
                    accrual,
                )

        if "USD" in rates:
            cash = float(portfolio.get("USD", 0.0))
            usd_accrual = cash * float(rates["USD"]) * (days_elapsed / 365.0)
            total_accrual += usd_accrual
            logger.info(
                "Accrued carry for USD: cash=%.2f, rate=%.4f, days=%.4f -> credit=%.4f USD",
                cash,
                rates["USD"],
                days_elapsed,
                usd_accrual,
            )

        if total_accrual != 0.0:
            with get_db_session() as session:
                bot_row = repository.get_bot_locked(session, self.bot_name)
                updated_portfolio = dict(bot_row.portfolio or {})
                updated_portfolio["USD"] = float(updated_portfolio.get("USD", 0.0)) + total_accrual
                bot_row.portfolio = updated_portfolio
                repository.update_bot(bot_row, session=session)
            logger.info("Total carry accrued for %s: %.4f USD", self.bot_name, total_accrual)

        return total_accrual

    def run(self) -> None:
        """
        Execute one iteration of the bot and log results.

        Catches exceptions and logs them to the database before re-raising.
        """
        bot_name = self.bot_name
        decision = -2
        try:
            # First of all: a split not yet applied makes the book look 1/ratio
            # its size, and the strategy would "buy the dip" (utils/splits.py).
            splits.apply_splits(bot_name)
            if options.option_legs(self.dbBot.portfolio):
                # Before the strategy runs, so it sees a book with no dead contracts.
                self._portfolio_manager.roll_and_settle_options(
                    roll_dte=getattr(self, "OPTION_ROLL_DTE", 7),
                    target_dte=getattr(self, "OPTION_TARGET_DTE", 30),
                    target_delta=getattr(self, "OPTION_TARGET_DELTA", None),
                    settlement=getattr(self, "OPTION_SETTLEMENT", "cash"),
                )
            if getattr(self, "CARRY_ACCRUAL", False):
                self._accrue_carry()
            decision = self.makeOneIteration()
            portfolio = self.dbBot.portfolio  # read after the iteration traded
            cash = portfolio.get("USD", 0)

            # Handle multi-asset bots gracefully
            if self.symbol:
                holding = self._position_qty(self.symbol)
                holding_info = f"Holding: {holding}"
            else:
                # For multi-asset bots, show portfolio summary
                non_usd_holdings = {k: v for k, v in portfolio.items() if k != "USD" and v != 0}
                holding_info = f"Holdings: {len(non_usd_holdings)} assets"

            logger.info("Decision: %s", decision)
            with get_db_session() as session:
                run = RunLog(
                    bot_name=bot_name,
                    success=True,
                    result=f"Decision: {decision}, Cash: {cash}, {holding_info}",
                )
                session.add(run)
                # Context manager will commit automatically
        except Exception as e:
            logger.error("Error in makeOneIteration: %s", e)
            with get_db_session() as session:
                run = RunLog(
                    bot_name=bot_name,
                    success=False,
                    result=str(e),
                )
                session.add(run)
                # Context manager will commit automatically
            raise e

    def get_ai_tools(self) -> list[Any]:
        """
        Return custom LangChain tools for this bot. Override in subclasses to add
        bot-specific tools (e.g. get_tradeable_symbols, run_optimization).
        These are merged with the base tools when calling run_ai().
        """
        return []

    def run_ai(
        self,
        system_prompt: str,
        user_message: str,
        model: str | None = None,
        max_tool_rounds: int = 5,
        extra_tools: list[Any] | None = None,
        tool_names: list[str] | None = None,
    ) -> str:
        """
        Run the AI with tools (market data, portfolio, recent trades, plus any custom tools) bound to this bot.
        Uses the main LLM (OPENROUTER_MAIN_MODEL, default deepseek/deepseek-v3.2).
        Pass model= to override. Merge custom tools via get_ai_tools() or extra_tools=.
        Optional tool_names= whitelists which base tools to include. Requires OPENROUTER_API_KEY.
        """
        from .aitools import run_ai_with_tools

        merged_extra = list(self.get_ai_tools()) + (extra_tools or [])
        return run_ai_with_tools(
            system_prompt,
            user_message,
            self,
            model=model,
            max_tool_rounds=max_tool_rounds,
            extra_tools=merged_extra if merged_extra else None,
            tool_names=tool_names,
        )

    def run_ai_simple(
        self,
        system_prompt: str,
        user_message: str,
        model: str | None = None,
    ) -> str:
        """
        Run the AI for a single-turn, no-tools task (summarization, extraction,
        classification, rewriting). Uses the cheap LLM (OPENROUTER_CHEAP_MODEL,
        default openrouter/free). Use run_ai() when you need tool access.
        """
        from .aitools import run_ai_simple as _run_ai_simple

        return _run_ai_simple(system_prompt, user_message, model=model)

    def run_ai_simple_with_fallback(
        self,
        system_prompt: str,
        user_message: str,
        sanity_check: Callable[[str], bool] | None = None,
        fallback_to_main: bool = True,
    ) -> str:
        """
        Run a simple (no-tools) task with cheap LLM first; verify output for sanity;
        if validation fails, retry with main LLM. Prefer this over run_ai_simple when
        you want to save cost but still guarantee sane results.

        sanity_check: Optional callable(response) -> bool. If None, uses a default
            check (non-empty, no refusal/error prefix).
        fallback_to_main: If True and sanity check fails, retry with main model.
        """
        from .aitools import run_ai_simple_with_fallback as _run_with_fallback

        return _run_with_fallback(
            system_prompt,
            user_message,
            sanity_check=sanity_check,
            fallback_to_main=fallback_to_main,
        )

    def makeOneIteration(self) -> int:
        """
        Execute one iteration of the trading bot.

        Default implementation:
        1. Fetches data with technical indicators
        2. Gets decision by applying decisionFunction() to data
        3. Executes buy/sell based on decision

        **When to override:**
        - Multi-asset bots (must override if self.symbol is None)
        - External data sources (e.g., Fear & Greed Index API)
        - Portfolio optimization strategies
        - Custom data processing beyond row-by-row logic

        **When NOT to override:**
        - Simple single-asset strategies (just implement decisionFunction() instead)
        - Strategies that only need different timeframes (set interval/period in __init__)

        Returns:
            -1: Sold
             0: No action
             1: Bought

        Raises:
            NotImplementedError: If self.symbol is None (multi-asset bot) and method not overridden
        """
        # Truly uninitialized bot (no symbol and no tickers)
        if self.symbol is None and len(self.tickers) == 0:
            raise NotImplementedError(
                "Bot has no symbol or tickers configured. "
                "Pass symbol= for single-asset or tickers= for multi-asset bots."
            )

        # targetWeights path: takes precedence over the -1/0/1 paths, and works
        # for any ticker count. Must come before the multi-ticker check.
        if type(self).targetWeights is not Bot.targetWeights:
            return self._run_target_weights_iteration()

        # Multi-ticker path: delegate to _run_multi_ticker_iteration
        if len(self.tickers) > 1:
            return self._run_multi_ticker_iteration()

        # Single-asset path
        data = self.getYFDataWithTA(saveToDB=True, interval=self.interval, period=self.period)
        # Make full dataset available so decisionFunction can access history
        # (e.g. Hurst exponent, rolling z-scores) without overriding makeOneIteration.
        self.data = data
        self.datasettings = (self.interval, self.period)
        decision = self.getLatestDecision(data)
        cash = self.dbBot.portfolio.get("USD", 0)
        holding = self._position_qty(self.symbol) if self.symbol is not None else 0
        if decision == 1 and cash > 0 and self.symbol is not None:
            self.buy(self.symbol)
            return 1
        elif decision == -1 and holding > 0 and self.symbol is not None:
            self.sell(self.symbol)
            return -1
        else:
            logger.info("No trade action taken (hold).")
        return 0

    def _multi_ticker_target_weights(
        self,
        decisions: dict[str, int],
        prices: dict[str, float],
        portfolio: dict[str, float],
    ) -> dict[str, float]:
        """
        Turn per-ticker signals into target portfolio weights.

        Pure: no I/O, no DB, no mutation of self. All of the allocation policy
        lives here so it can be unit-tested exhaustively — which matters because
        the caller reconciles the WHOLE BOOK in one transaction, so a mistake
        here liquidates a position rather than merely mis-sizing it.

        Rules, each a deliberate choice:
          * The divisor is len(tradeable_tickers) — benchmarks are excluded.
          * signal ==  1  -> one full equal-weight sleeve (buy up OR trim down).
          * signal == -1  -> zero. A full exit, so the no-trade band cannot
                             strand a small position that was told to leave.
          * signal ==  0  -> HOLD: never funded, but capped at one sleeve.
                             "Don't add" is a statement about initiating
                             exposure; the cap is a risk limit that applies
                             whatever the signal. Funding a 0 leg would be a
                             semantic inversion for KronosTraderBot, which
                             returns 0 for "no prediction available" and would
                             then buy every symbol it has no opinion about.
          * A held benchmark is sold — declaring it non-tradeable declares it is
            not part of the book, and nothing else could ever exit it.
          * A held symbol outside self.tickers keeps its exact current weight and
            is excluded from the sizing base, unless LIQUIDATE_UNTRACKED. Default
            off because KronosTraderBot rebuilds its universe from the
            predictions table every run: a one-day gap would otherwise liquidate
            and re-enter the entire book.
          * An unpriceable ticker leaves the divisor rather than being sized
            against an assumed value of zero (which would buy a full sleeve on
            top of a position already held).

        Returns weights summing to 1.0 (USD absorbs the residual), or {} if the
        portfolio cannot be sized this run.
        """
        benchmarks = set(self.benchmark_tickers)
        held = {s: q for s, q in portfolio.items() if s != "USD" and q > DUST_QTY}
        cash = float(portfolio.get("USD", 0.0))

        def _px(sym: str) -> float:
            p = prices.get(sym) or 0.0
            return float(p) if p > 0 else 0.0

        # Unpriceable holdings contribute 0 — which is exactly how
        # rebalance_portfolio values them, so our weights and its valuation agree
        # and it computes diff == 0 and leaves them alone.
        unpriceable = [s for s in held if _px(s) <= 0]
        if unpriceable:
            logger.error(
                "%s: no price for held symbols %s — valuing them at 0 and not trading them",
                self.bot_name,
                sorted(unpriceable),
            )

        values = {s: q * _px(s) for s, q in held.items()}
        total_value = cash + sum(values.values())
        if total_value <= 0:
            logger.warning("%s: portfolio values at $0 — nothing to rebalance", self.bot_name)
            return {}

        tradeable = [t for t in self.tradeable_tickers if _px(t) > 0]
        dropped = [t for t in self.tradeable_tickers if _px(t) <= 0]
        if dropped:
            logger.error("%s: dropping unpriceable tickers from this run: %s", self.bot_name, dropped)
        if not tradeable:
            logger.error("%s: no priceable tradeable tickers — skipping rebalance", self.bot_name)
            return {}

        tradeable_set = set(tradeable)
        keep: dict[str, float] = {}
        if not self.LIQUIDATE_UNTRACKED:
            keep = {s: v for s, v in values.items() if s not in tradeable_set and s not in benchmarks and v > 0}
        if keep:
            logger.warning(
                "%s: holding $%.2f in symbols outside its universe (%s); excluded from the "
                "sizing base and left untouched. Set LIQUIDATE_UNTRACKED to sell them.",
                self.bot_name,
                sum(keep.values()),
                sorted(keep),
            )
        stranded = {s: v for s, v in values.items() if s in benchmarks and v > 0}
        if stranded:
            logger.warning(
                "%s: liquidating benchmark holdings %s ($%.2f) — benchmarks are not tradeable",
                self.bot_name,
                sorted(stranded),
                sum(stranded.values()),
            )

        investable = total_value - sum(keep.values())
        if investable <= 0:
            logger.warning("%s: nothing investable after untracked holdings", self.bot_name)
            return {}

        target_per_leg = investable / len(tradeable)

        target_values: dict[str, float] = dict(keep)
        for ticker in tradeable:
            signal = decisions.get(ticker, 0)
            current = values.get(ticker, 0.0)
            if signal == -1:
                continue  # target zero: omit entirely, rebalance sells it out
            wanted = target_per_leg if signal == 1 else min(current, target_per_leg)
            if wanted > 0:
                target_values[ticker] = wanted

        weights = {s: v / total_value for s, v in target_values.items() if v > 0}
        non_usd = sum(weights.values())
        if non_usd > 1.0:  # float defence only; the arithmetic above cannot exceed 1
            logger.error("%s: target weights summed to %.6f — scaling down", self.bot_name, non_usd)
            weights = {s: w / non_usd for s, w in weights.items()}
            non_usd = 1.0
        weights["USD"] = max(0.0, 1.0 - non_usd)
        return weights

    def _coerce_target_weights(
        self,
        raw: dict[str, float],
        allowed: set[str],
        held_weights: dict[str, float] | None = None,
        pinned: set[str] | None = None,
    ) -> dict[str, float]:
        """
        Validate and clamp a targetWeights() return value into a tradeable book.

        Pure: no I/O, no DB, no mutation of self — the same discipline as
        _multi_ticker_target_weights and for the same reason. The caller
        reconciles the WHOLE book against this, so a mistake here liquidates
        positions rather than merely mis-sizing them.

        Every correction is logged rather than raised. A strategy that returns
        weights summing to 1.02 should trade at 1.00, not fail its CronJob; a
        strategy that names a ticker it cannot trade should skip that leg, not
        take the whole book to cash. The one thing never silently corrected is a
        weight going somewhere it was not allowed — that is dropped, and
        crucially NOT redistributed, so a buggy bot under-invests (visible in
        the cash balance) instead of quietly over-weighting its other legs.

        Args:
            raw: What targetWeights() returned. Untrusted.
            allowed: Tickers that may receive weight — always derived from
                tradeable_tickers, which is what keeps benchmarks unfundable.
            held_weights: Current weight of each held symbol, for pinning
                holdings outside the universe. None on the backtest path, where
                the portfolio starts as pure cash and only ever trades tickers
                in the universe, so untracked holdings cannot arise.
            pinned: Universe tickers to treat as untracked for this run only —
                the ones whose data failed to load under MIN_UNIVERSE_COVERAGE.
                A holding in one keeps its current weight instead of being
                read as an exit.

        Returns:
            Weights including a "USD" residual, summing to 1.0. Never empty:
            an empty or all-zero input means "go flat", which is {"USD": 1.0}.
            (Deliberately unlike _multi_ticker_target_weights' {}, which means
            "cannot size this run" — a targetWeights bot saying nothing is
            making a statement, not failing to make one.)
        """
        bot_name = getattr(self, "bot_name", self.__class__.__name__)
        allow_short = bool(getattr(self, "ALLOW_SHORT", False))
        max_gross = float(getattr(self, "MAX_GROSS", 1.0))

        weights: dict[str, float] = {}
        dropped_unknown: list[str] = []
        for symbol, value in (raw or {}).items():
            if symbol == "USD":
                continue  # cash is the residual; a bot cannot dictate it
            try:
                weight = float(value)
            except (TypeError, ValueError):
                logger.error("%s: targetWeights gave non-numeric weight for %s: %r", bot_name, symbol, value)
                continue
            if not math.isfinite(weight):
                logger.error("%s: targetWeights gave non-finite weight for %s: %r", bot_name, symbol, value)
                continue
            if symbol not in allowed:
                dropped_unknown.append(symbol)
                continue
            if allow_short:
                weights[symbol] = weight
            else:
                # Clamp rather than drop: normalize_weights documents that a key at
                # 0.0 means "sell it" while an absent key means "leave it alone",
                # and a bot asking for a negative weight is asking to be out.
                weights[symbol] = max(0.0, weight)

        if dropped_unknown:
            logger.warning(
                "%s: targetWeights named symbols it may not trade (%s) — dropped, NOT redistributed",
                bot_name,
                sorted(dropped_unknown),
            )

        if allow_short:
            gross = gross_weight(weights)
            if gross > max_gross:
                if gross > max_gross + WEIGHT_SUM_TOLERANCE:
                    logger.error(
                        "%s: targetWeights gross %.6f exceeded MAX_GROSS %.6f — scaling down",
                        bot_name,
                        gross,
                        max_gross,
                    )
                scale = max_gross / gross
                weights = {s: w * scale for s, w in weights.items()}
        else:
            total = positive_weight_sum(weights)
            if total > 1.0:
                if total > 1.0 + WEIGHT_SUM_TOLERANCE:
                    logger.error("%s: targetWeights summed to %.6f — scaling down to 1.0", bot_name, total)
                weights = normalize_weights(weights)
                total = positive_weight_sum(weights)

        # Holdings outside the universe keep their exact current weight and are
        # excluded from the strategy's budget — same rule as
        # _multi_ticker_target_weights, so the two paths cannot disagree about
        # what "untracked" means. Benchmarks are excluded from the pin, so a
        # held benchmark is absent from the target and gets liquidated.
        if held_weights and not getattr(self, "LIQUIDATE_UNTRACKED", False):
            universe = set(getattr(self, "tickers", ()) or ()) - (pinned or set())
            keep = {s: w for s, w in held_weights.items() if s != "USD" and s not in universe and w > 0}
            if keep:
                kept_total = min(sum(keep.values()), 1.0)
                logger.warning(
                    "%s: holding %.1f%% in symbols outside its universe (%s); pinned and "
                    "excluded from the sizing budget. Set LIQUIDATE_UNTRACKED to sell them.",
                    bot_name,
                    kept_total * 100,
                    sorted(keep),
                )
                budget = max(0.0, 1.0 - kept_total)
                if not allow_short:
                    if total > budget and total > 0:
                        weights = {s: w * budget / total for s, w in weights.items()}
                else:
                    curr_gross = gross_weight(weights)
                    if curr_gross > budget and curr_gross > 0:
                        weights = {s: w * budget / curr_gross for s, w in weights.items()}
                weights.update(keep)

        if allow_short:
            residual = 1.0 - sum(weights.values())
            if abs(residual) < 1e-12:
                residual = 0.0
            weights["USD"] = residual
        else:
            residual = 1.0 - positive_weight_sum(weights)
            weights["USD"] = max(0.0, residual)
        # Free invariant assert: every caller downstream assumes this holds.
        require_normalized(weights, context=f"{bot_name} targetWeights")
        return weights

    def _run_multi_ticker_iteration(self) -> int:
        """
        Execute one live-trading iteration for a multi-ticker bot.

        Loads data for every ticker (benchmarks included, so cross-ticker
        strategies see them in self.datas), asks for a decision on the tradeable
        ones only, converts those decisions into target weights, and reconciles
        the whole book in ONE locked transaction via rebalancePortfolio().

        The previous implementation issued N separate buy/sell transactions in
        ticker order. Because PortfolioManager.buy silently clamps to available
        cash and never retries, sale proceeds arrived AFTER every buy had already
        been sized against pre-sale cash — permanent, silent under-investment
        whenever a sell sorted after a buy. rebalance_portfolio executes all
        sells before any buy inside one transaction, which fixes that
        structurally, and gives correct partial trimming for free.

        Returns:
            Number of legs whose target differs materially from their current value
        """
        tradeable = self.tradeable_tickers

        # Phase 1: load ALL tickers so self.datas is complete before any
        # decisionFunction call (GoldenButterflyMomBot reads self.datas[SPY]).
        for ticker in self.tickers:
            self.datas[ticker] = self.getYFDataWithTA(
                symbol=ticker,
                saveToDB=True,
                interval=self.interval,
                period=self.period,
            )

        # Phase 2: decide. A benchmark is never asked for a decision at all.
        decisions: dict[str, int] = {}
        for ticker in tradeable:
            self._current_ticker = ticker
            decisions[ticker] = self.getLatestDecision(self.datas[ticker])
        logger.info("%s decisions: %s", self.bot_name, decisions)

        # Phase 3: one batch price read — the same call rebalance_portfolio uses
        # to value the book, so our weights and its valuation cannot disagree.
        portfolio = dict(self.dbBot.portfolio or {})
        symbols = sorted({*self.tickers, *(s for s in portfolio if s != "USD")})
        prices = self.getLatestPricesBatch(symbols)

        weights = self._multi_ticker_target_weights(decisions, prices, portfolio)
        if not weights:
            return 0

        # Warm the module-level TTL price cache from data we already hold, so the
        # per-leg get_latest_price calls inside the rebalance are cache hits
        # rather than yfinance I/O executed while holding the bots row lock.
        for ticker in tradeable:
            try:
                self.getLatestPrice(ticker)
            except Exception as exc:
                logger.warning("Price prewarm failed for %s: %s", ticker, exc)

        total_value = portfolio.get("USD", 0.0) + sum(portfolio.get(s, 0.0) * (prices.get(s) or 0.0) for s in symbols)
        moves = sum(
            1
            for sym, w in weights.items()
            if sym != "USD" and abs(w * total_value - portfolio.get(sym, 0.0) * (prices.get(sym) or 0.0)) > 1.0
        )
        logger.info(
            "%s target weights: %s",
            self.bot_name,
            {s: round(w, 4) for s, w in sorted(weights.items())},
        )
        self.rebalancePortfolio(weights)
        return moves

    def _run_target_weights_iteration(self) -> int:
        """
        Execute one live-trading iteration for a targetWeights bot.

        Deliberately mirrors _run_multi_ticker_iteration phase for phase — load
        every ticker, read prices in one batch, reconcile the whole book in a
        single rebalancePortfolio call — so the only thing that differs between
        the two bot types is how the target is computed. Both then share the
        backtest's execution semantics, which is what makes live/backtest parity
        assertable rather than hoped for.

        Returns:
            Number of legs whose target differs materially from their current value
        """

        # Load ALL tickers, benchmarks included: targetWeights is handed the
        # whole universe because cross-sectional strategies rank across it.
        load = self.getYFDataWithTA if self.LIVE_NEEDS_TA else self.getYFData
        for ticker in self.tickers:
            self.datas[ticker] = load(
                symbol=ticker,
                saveToDB=True,
                interval=self.interval,
                period=self.period,
            )

        rows: dict[str, pd.Series] = {}
        missing: set[str] = set()
        for ticker in self.tickers:
            df = self.datas.get(ticker)
            if df is None or df.empty:
                missing.add(ticker)
                continue
            rows[ticker] = df.iloc[-1]

        if missing:
            # A missing ticker would reach targetWeights as an absent row, come
            # back with no weight, and be read as a deliberate full exit —
            # liquidating a position because of a data outage. So either refuse
            # the run (the default) or, for a large universe that opted in via
            # MIN_UNIVERSE_COVERAGE, let the gaps sit out with any holding in
            # them pinned. Benchmarks are never optional: a strategy reading one
            # as its baseline would silently compute against nothing.
            coverage = len(rows) / len(self.tickers)
            missing_benchmark = missing & set(self.benchmark_tickers)
            if coverage < self.MIN_UNIVERSE_COVERAGE or missing_benchmark:
                logger.error(
                    "%s: no data for %s (coverage %.0f%%, need %.0f%%) — skipping this run "
                    "rather than trading a partial universe",
                    self.bot_name,
                    sorted(missing),
                    coverage * 100,
                    self.MIN_UNIVERSE_COVERAGE * 100,
                )
                return 0
            logger.warning(
                "%s: no data for %s — they sit out this run, any holding in them is pinned",
                self.bot_name,
                sorted(missing),
            )

        portfolio = dict(self.dbBot.portfolio or {})
        symbols = sorted({*self.tickers, *(s for s in portfolio if s != "USD")})
        prices = self.getLatestPricesBatch(symbols)

        # An unpriceable ticker leaves the universe rather than being sized
        # against an assumed value of zero.
        allowed = {t for t in self.tradeable_tickers if t not in missing and (prices.get(t) or 0.0) > 0}
        dropped = [t for t in self.tradeable_tickers if t not in allowed and t not in missing]
        if dropped:
            logger.error("%s: dropping unpriceable tickers from this run: %s", self.bot_name, dropped)
        if not allowed:
            logger.error("%s: no priceable tradeable tickers — skipping rebalance", self.bot_name)
            return 0

        total_value = portfolio.get("USD", 0.0) + sum(portfolio.get(s, 0.0) * (prices.get(s) or 0.0) for s in symbols)
        if total_value <= 0:
            logger.warning("%s: portfolio values at $0 — nothing to rebalance", self.bot_name)
            return 0

        held_weights = {
            s: (q * (prices.get(s) or 0.0)) / total_value for s, q in portfolio.items() if s != "USD" and q > DUST_QTY
        }

        try:
            raw = self.targetWeights(rows)
        except Exception:
            # Let run() record a failed RunLog. Trading a half-computed book is
            # worse than not trading: the CronJob goes red and someone looks.
            logger.exception("%s: targetWeights raised", self.bot_name)
            raise

        if raw is None:
            logger.info("%s: targetWeights returned None — no rebalance this run", self.bot_name)
            return 0

        weights = self._coerce_target_weights(raw, allowed, held_weights=held_weights, pinned=missing)

        # Warm the module-level TTL price cache from data we already hold, so the
        # per-leg get_latest_price calls inside the rebalance are cache hits
        # rather than yfinance I/O executed while holding the bots row lock.
        for ticker in sorted(allowed):
            try:
                self.getLatestPrice(ticker)
            except Exception as exc:
                logger.warning("Price prewarm failed for %s: %s", ticker, exc)

        moves = sum(
            1
            for sym, w in weights.items()
            if sym != "USD" and abs(w * total_value - portfolio.get(sym, 0.0) * (prices.get(sym) or 0.0)) > 1.0
        )
        logger.info(
            "%s target weights: %s",
            self.bot_name,
            {s: round(w, 4) for s, w in sorted(weights.items())},
        )
        self.rebalancePortfolio(weights)
        return moves

    def local_optimize(
        self,
        param_grid: dict[str, list[Any]] | None = None,
        objective: str = "alpha_t",
        initial_capital: float = 10000.0,
        n_jobs: int | None = None,
        param_sample_ratio: float = 1.0,
    ) -> dict[str, Any]:
        """
        Local-only helper: run hyperparameter optimization for this bot's class.

        Uses either the provided param_grid or self.param_grid (if defined as class attribute).
        Prints the best combination in a format easy to copy-paste into __init__ defaults.

        Args:
            param_grid: Optional parameter grid to use. If None, uses self.param_grid or class attribute.
            objective: Metric to maximize, one of hyperparameter_tuning.OBJECTIVES
                       (default "alpha_t": t-stat of alpha vs QQQ)
            initial_capital: Starting capital for backtests
            n_jobs: Number of parallel jobs (None = auto-detect)
            param_sample_ratio: Fraction of param combinations to test (0.0–1.0). 1.0 = all (default).

        Returns:
            Full optimization results dictionary

        Raises:
            ValueError: If no param_grid is defined
        """
        from .hyperparameter_tuning import tune_hyperparameters

        self._assert_backtestable()

        # Use provided grid, or fall back to class attribute
        grid = param_grid or getattr(self, "param_grid", None) or self.__class__.param_grid
        if not grid:
            raise ValueError(
                f"No param_grid defined for {self.__class__.__name__}. "
                f"Either define param_grid as a class attribute or pass it to local_optimize()."
            )

        logger.info("=" * 60)
        logger.info(f"Hyperparameter optimization for {self.__class__.__name__}")
        logger.info("=" * 60)

        results = tune_hyperparameters(
            self.__class__,
            grid,
            objective=objective,
            initial_capital=initial_capital,
            verbose=True,
            n_jobs=n_jobs,
            param_sample_ratio=param_sample_ratio,
        )

        logger.info("\n" + "=" * 60)
        logger.info("Best parameters (paste into __init__ defaults):")
        logger.info("=" * 60)
        for key, value in results["best_params"].items():
            logger.info(f"    {key}: {value},")

        return results

    def local_backtest(self, initial_capital: float = 10000.0) -> dict[str, Any]:
        """
        Local-only helper: run a backtest with current instance parameters.

        Args:
            initial_capital: Starting capital for backtest

        Returns:
            Backtest results dictionary
        """
        from .backtest import backtest_bot

        self._assert_backtestable()
        if getattr(self, "USE_OPTIONS", False):
            logger.warning(
                "%s trades options live, but this backtest holds the UNDERLYING: "
                "yfinance has no historical chains, so these numbers are not the option P&L.",
                self.bot_name,
            )
        results = backtest_bot(self, initial_capital=initial_capital)
        logger.info(f"\n--- Backtest Results: {self.bot_name} ---")
        logger.info(f"Yearly Return: {results['yearly_return']:.2%}")
        logger.info(f"Buy & Hold Return: {results['buy_hold_return']:.2%}")
        logger.info(f"Outperformance vs B&H: {(results['yearly_return'] - results['buy_hold_return']):+.2%}")
        logger.info(f"Sharpe Ratio: {results['sharpe_ratio']:.2f}")
        if results.get("alpha") is not None:
            logger.info(
                f"Alpha vs QQQ: {results['alpha']:+.2%}/yr (t={results['alpha_t']:.2f}), "
                f"Beta: {results['beta']:.2f}, Corr: {results['benchmark_corr']:.2f}"
            )
        else:
            logger.info("Alpha vs QQQ: n/a (no QQQ data overlapping the backtest)")
        logger.info(f"Number of Trades: {results['nrtrades']}")
        logger.info(f"Max Drawdown: {results['maxdrawdown']:.2%}")
        return results

    def local_development(
        self,
        param_grid: dict[str, list[Any]] | None = None,
        objective: str = "alpha_t",
        initial_capital: float = 10000.0,
        n_jobs: int | None = None,
        param_sample_ratio: float = 1.0,
    ) -> dict[str, Any]:
        """
        Convenience wrapper for the typical local development workflow:

        1) Optimize hyperparameters for this bot's class
        2) Backtest a bot instance constructed with the best parameters

        Does NOT modify __init__ defaults; you still paste them manually.

        Args:
            param_grid: Optional parameter grid to use. If None, uses self.param_grid or class attribute.
            objective: Metric to maximize, one of hyperparameter_tuning.OBJECTIVES
                       (default "alpha_t": t-stat of alpha vs QQQ)
            initial_capital: Starting capital for backtests
            n_jobs: Number of parallel jobs (None = auto-detect)
            param_sample_ratio: Fraction of param combinations to test (0.0–1.0). 1.0 = all (default).
                               e.g. 0.2 = randomly test 20% of the grid.

        Returns:
            Optimization results dictionary with 'best_params' and performance metrics

        Example:
            bot = MyBot()
            results = bot.local_development()
            # Prints best parameters in copy-paste format
            # Then backtests with those parameters
            # Copy the printed parameters into __init__ defaults
        """
        self._assert_backtestable()

        # Step 1: Optimize
        opt_results = self.local_optimize(
            param_grid=param_grid,
            objective=objective,
            initial_capital=initial_capital,
            n_jobs=n_jobs,
            param_sample_ratio=param_sample_ratio,
        )

        # Step 2: Backtest with best parameters
        logger.info("\n" + "=" * 60)
        logger.info("Backtesting with best parameters...")
        logger.info("=" * 60)
        best_params = opt_results["best_params"]
        for key, value in best_params.items():
            logger.info(f"  {key}: {value}")
        best_bot = self.__class__(**best_params)
        best_bot.local_backtest(initial_capital=initial_capital)

        return opt_results
