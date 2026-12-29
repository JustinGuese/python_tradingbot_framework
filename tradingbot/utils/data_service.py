"""Data service for fetching and managing market data."""

import logging

import pandas as pd
import yfinance as yf
from cachetools import TTLCache
from ta import add_all_ta_features

from . import options
from .config import (
    FRESHNESS_TOLERANCE_MINUTES,
    PRICE_CACHE_MAXSIZE,
    PRICE_CACHE_TTL,
    REQUIRED_DATA_COLUMNS,
)
from .db import HistoricData, get_db_session
from .helpers import (
    ensure_utc_series,
    ensure_utc_timestamp,
    parse_period_to_date_range,
    validate_dataframe_columns,
)
from .historic_repository import HistoricDataRepository
from .satellite.fx import (
    AUD_SYMBOLS,
    MissingFXError,
    convert_ohlcv_to_usd,
    convert_symbols_to_usd,
    fetch_fx_history,
    fetch_latest_fx_rate,
    is_aud_symbol,
)

logger = logging.getLogger(__name__)

# TTL cache for getLatestPrice
_price_cache = TTLCache(maxsize=PRICE_CACHE_MAXSIZE, ttl=PRICE_CACHE_TTL)


class DataService:
    """
    Service for fetching and managing market data from Yahoo Finance and database.

    Caching Behavior:
    - Instance-level cache: `self.data` and `self.datasettings` cache the last fetched
      (interval, period) combination per DataService instance. This is useful for
      repeated calls within the same instance but does not persist across instances.
    - Database persistence: For cross-run data reuse (e.g., in hyperparameter tuning
      or multiple backtests), set `save_to_db=True` when fetching data. Subsequent
      calls (even from new DataService instances) will check the database first and
      only fetch from yfinance if data is missing or stale (older than
      FRESHNESS_TOLERANCE_MINUTES).
    - Best practice: Use `save_to_db=True` for historical backtests and tuning to
      enable efficient data reuse across multiple runs.
    """

    def __init__(self):
        """Initialize the data service."""
        self.data: pd.DataFrame | None = None
        self.datasettings: tuple[str | None, str | None] = (None, None)
        # Repository responsible for all historic_data table access.
        self._repo = HistoricDataRepository()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _clean_yf_ohlcv(df: pd.DataFrame) -> pd.DataFrame:
        """
        Clean raw yfinance OHLCV data.

        - Drops rows where all OHLCV fields are NaN.
        - Drops rows where the close price is NaN (most consumers rely on close).
        """
        if df.empty:
            return df

        ohlcv_cols = [c for c in ["open", "high", "low", "close", "volume"] if c in df.columns]
        if not ohlcv_cols:
            return df

        mask_all_nan = df[ohlcv_cols].isna().all(axis=1)
        if "close" in df.columns:
            mask_close_nan = df["close"].isna()
            mask_bad = mask_all_nan | mask_close_nan
        else:
            mask_bad = mask_all_nan

        if not mask_bad.any():
            return df

        return df.loc[~mask_bad].copy()

    @staticmethod
    def _merge_db_and_yf(db_data: pd.DataFrame, yf_data: pd.DataFrame) -> pd.DataFrame:
        """Merge DB and yfinance data, de-duplicating on timestamp and sorting."""
        if db_data is None or db_data.empty:
            return yf_data.reset_index(drop=True)
        data = pd.concat([db_data, yf_data], ignore_index=True)
        data = data.drop_duplicates(subset=["timestamp"], keep="last")
        return data.sort_values("timestamp").reset_index(drop=True)

    def get_data_from_db(
        self,
        symbol: str,
        interval: str = "1d",
        start_date: pd.Timestamp | None = None,
        end_date: pd.Timestamp | None = None,
    ) -> pd.DataFrame:
        """
        Load data from database for a symbol at a given bar size.

        Args:
            symbol: Trading symbol to query
            interval: Bar size to read, e.g. "1m", "1d". Rows of other intervals
                      are never returned — mixing them corrupts every downstream
                      TA indicator (see HistoricData's docstring).
            start_date: Optional start date (timezone-aware UTC)
            end_date: Optional end date (timezone-aware UTC)

        Returns:
            DataFrame with columns: symbol, interval, timestamp, open, high, low, close, volume
            Empty DataFrame if no data found
        """
        # Delegate core DB access to the repository and normalize timestamps to UTC.
        data = self._repo.get_range(symbol=symbol, interval=interval, start_date=start_date, end_date=end_date)
        if data.empty:
            return data

        if "timestamp" in data.columns:
            data["timestamp"] = pd.to_datetime(data["timestamp"])
            data["timestamp"] = ensure_utc_series(data["timestamp"])

        return data

    def _convert_if_aud(self, df: pd.DataFrame, symbol: str, interval: str, period: str) -> pd.DataFrame:
        """Convert AUD symbols to USD on exit without mutating stored AUD frames."""
        if not is_aud_symbol(symbol) or df.empty:
            return df
        fx_period = "5d" if interval == "1d" and period == "1d" else period
        fx = fetch_fx_history(self, interval=interval, period=fx_period)
        return convert_ohlcv_to_usd(df, fx)

    def get_yf_data(
        self,
        symbol: str,
        interval: str = "1m",
        period: str = "1d",
        save_to_db: bool = False,
        use_cache: bool = True,
    ) -> pd.DataFrame:
        """
        Fetch market data from Yahoo Finance, checking database first.

        Data fetching strategy:
        1. If use_cache=True and instance cache matches (interval, period), return cached data
        2. Otherwise, check database for existing data in the requested date range
        3. If DB data exists and is fresh (within FRESHNESS_TOLERANCE_MINUTES), use it
        4. If DB data is missing or stale, fetch from yfinance
        5. If save_to_db=True, save fetched data to database for future reuse

        Note: For repeated backtests or hyperparameter tuning, set save_to_db=True
        on the first fetch to populate the database. Subsequent fetches (even from
        new DataService instances) will reuse DB data and avoid yfinance calls.

        Args:
            symbol: Trading symbol
            interval: Data interval (e.g., "1m", "5m", "1h", "1d")
            period: Data period (e.g., "1d", "5d", "1mo", "1y")
            save_to_db: Whether to save fetched data to database. Set to True for
                       historical backtests to enable data reuse across runs.
            use_cache: Whether to use instance-level cached data if available.
                      Cache is per-instance and does not persist across instances.

        Returns:
            DataFrame with columns: symbol, timestamp, open, high, low, close, volume
        """
        # Check cache first: only use if it contains data for the requested symbol
        # (cache key is interval+period only, so cache may hold a different symbol)
        if (
            use_cache
            and (interval, period) == self.datasettings
            and self.data is not None
            and "symbol" in self.data.columns
            and symbol in self.data["symbol"].values
        ):
            cached = self.data[self.data["symbol"] == symbol].copy()
            return self._convert_if_aud(cached, symbol, interval=interval, period=period)
        # Cached data is for another symbol; fall through to fetch requested symbol

        # Plain if/raise (not assert): asserts are stripped under `python -O`,
        # which would silently disable this validation in optimised interpreters.
        if not symbol:
            raise ValueError("Symbol must be provided")

        # Calculate date range from period
        start_date, end_date = parse_period_to_date_range(period)

        # Try to load from DB first
        db_data = self.get_data_from_db(symbol=symbol, interval=interval, start_date=start_date, end_date=end_date)

        # Check if DB data is fresh enough AND covers the full requested range
        need_yf_fetch = False
        if db_data.empty:
            need_yf_fetch = True
        else:
            # Coverage check: if DB data doesn't start early enough, refetch
            if start_date is not None:
                earliest_db_ts = ensure_utc_timestamp(db_data["timestamp"].min())
                if earliest_db_ts > ensure_utc_timestamp(start_date) + pd.Timedelta(days=5):
                    need_yf_fetch = True

            # Check freshness of latest DB data
            latest_db_timestamp = db_data["timestamp"].max()
            now = pd.Timestamp.now(tz="UTC")

            if interval == "1d":
                # For daily data, check if we have data for today or yesterday.
                # Markets are closed on weekends, so if it's Saturday/Sunday/Monday morning
                # and we have Friday's data, it's considered fresh.
                latest_db_date = latest_db_timestamp.date()
                today_date = now.date()
                yesterday_date = today_date - pd.Timedelta(days=1)

                # Heuristic for weekends/Monday (equities/FX only):
                # Cryptos (usually containing '-') trade 24/7 and don't get a weekend skip.
                is_crypto = "-" in symbol
                weekday = now.weekday()

                is_fresh = False
                if latest_db_date >= yesterday_date:
                    is_fresh = True
                elif not is_crypto:
                    # 0=Mon, 5=Sat, 6=Sun
                    if weekday == 0 and latest_db_date >= (today_date - pd.Timedelta(days=3)):
                        # It's Monday, and we have Friday's data. Fresh until market close.
                        if now.hour < 21:
                            is_fresh = True
                    elif weekday == 6 and latest_db_date >= (today_date - pd.Timedelta(days=2)):
                        # It's Sunday, and we have Friday's data.
                        is_fresh = True
                    elif weekday == 5 and latest_db_date >= (today_date - pd.Timedelta(days=1)):
                        # It's Saturday, and we have Friday's data.
                        is_fresh = True

                if not is_fresh:
                    need_yf_fetch = True
            else:
                # For intraday data, use time-based freshness check
                time_diff_minutes = (now - latest_db_timestamp).total_seconds() / 60
                if time_diff_minutes > FRESHNESS_TOLERANCE_MINUTES:
                    need_yf_fetch = True

        # Fetch from yfinance if needed
        if need_yf_fetch:
            yf_data = yf.download(symbol, interval=interval, period=period)
            # Plain if/raise (not assert): asserts are stripped under `python -O`,
            # which would silently disable this validation in optimised interpreters.
            if len(yf_data) == 0:
                raise ValueError(f"No data found for {symbol} with interval {interval} and period {period}")
            yf_data = yf_data.swaplevel(axis=1)
            yf_data = yf_data[symbol]
            yf_data = yf_data.reset_index()
            yf_data["symbol"] = symbol
            yf_data.columns = [col.lower() for col in yf_data.columns]
            # Handle both "date" and "datetime" column names
            if "date" in yf_data.columns and "datetime" not in yf_data.columns:
                yf_data.rename(columns={"date": "datetime"}, inplace=True)
            # Change order
            yf_data = yf_data[
                [
                    "symbol",
                    "datetime",
                    "open",
                    "high",
                    "low",
                    "close",
                    "volume",
                ]
            ]
            # Rename datetime to timestamp
            yf_data.rename(columns={"datetime": "timestamp"}, inplace=True)
            yf_data["timestamp"] = pd.to_datetime(yf_data["timestamp"])
            # Make timezone-aware (UTC) if not already
            yf_data["timestamp"] = ensure_utc_series(yf_data["timestamp"])
            # Clean out unusable OHLCV rows
            yf_data = self._clean_yf_ohlcv(yf_data)

            # Merge DB data with yfinance data, removing duplicates
            data = self._merge_db_and_yf(db_data, yf_data)

            # Save new data to DB if requested
            if save_to_db:
                self.add_pd_df_to_db(data, interval=interval)
        else:
            # Use DB data
            data = db_data

        if use_cache:
            self.datasettings = (interval, period)
            self.data = data

        return self._convert_if_aud(data, symbol, interval=interval, period=period)

    def get_yf_data_with_ta(
        self,
        symbol: str,
        interval: str = "1m",
        period: str = "1d",
        save_to_db: bool = False,
        features: list[str] | None = None,
    ) -> pd.DataFrame:
        """
        Fetch market data with technical analysis indicators.

        Args:
            symbol: Trading symbol
            interval: Data interval (e.g., "1m", "5m", "1h", "1d")
            period: Data period (e.g., "1d", "5d", "1mo", "1y")
            save_to_db: Whether to save fetched data to database
            features: Optional list of specific TA indicator column names to keep.
                      If provided, drops other TA columns to save memory.

        Returns:
            DataFrame with market data and technical analysis features
        """
        data = self.get_yf_data(symbol, interval, period, save_to_db)

        # TA library's ADX (window 14) raises IndexError below 2 * window rows
        MIN_ROWS_FOR_TA = 28
        if len(data) < MIN_ROWS_FOR_TA:
            logger.warning(
                "Insufficient data for TA (%d rows, need %d). Skipping TA features.", len(data), MIN_ROWS_FOR_TA
            )
            return data

        data = add_all_ta_features(data, open="open", high="high", low="low", close="close", volume="volume")

        if features is not None:
            base_cols = ["symbol", "timestamp", "open", "high", "low", "close", "volume"]
            cols_to_keep = base_cols + [f for f in features if f not in base_cols]
            available_cols = [c for c in cols_to_keep if c in data.columns]
            data = data[available_cols]

        # ffill() only — backward-looking, no future leakage.
        # bfill() removed: it filled warmup NaNs with future values (look-ahead bias).
        # fillna(0) converts remaining warmup NaNs to 0.0 (detectable as warmup sentinel in backtest).
        data = data.ffill().fillna(0)
        return data

    def get_yf_data_multiple(
        self,
        symbols: list[str],
        interval: str = "1d",
        period: str = "3mo",
        save_to_db: bool = True,
    ) -> pd.DataFrame:
        """
        Fetch market data for multiple symbols efficiently, checking database first.

        Args:
            symbols: List of trading symbols to fetch
            interval: Data interval (e.g., "1m", "5m", "1h", "1d")
            period: Data period (e.g., "1d", "5d", "1mo", "3mo", "1y")
            save_to_db: Whether to save fetched data to database for each symbol

        Returns:
            DataFrame with columns: symbol, timestamp, open, high, low, close, volume
            Combined data from all symbols in long format
        """
        if not symbols:
            raise ValueError("Symbols list cannot be empty")

        # Calculate date range from period
        start_date, end_date = parse_period_to_date_range(period)

        # Check DB first for each symbol
        db_data_list = []
        symbols_to_fetch = []

        logger.info(
            "Checking database for %d symbols (interval=%s, period=%s)...",
            len(symbols),
            interval,
            period,
        )

        for symbol in symbols:
            # For daily data, don't filter by end_date (which is "now") because data timestamps
            # are at market close, not current time. Just get all data from start_date onwards.
            if interval == "1d":
                db_data = self.get_data_from_db(symbol=symbol, interval=interval, start_date=start_date, end_date=None)
            else:
                db_data = self.get_data_from_db(
                    symbol=symbol, interval=interval, start_date=start_date, end_date=end_date
                )

            if db_data.empty:
                logger.info("No DB data for %s, fetching from yfinance", symbol)
                symbols_to_fetch.append(symbol)
            else:
                # Check freshness - for daily data, check if we have today's or yesterday's data
                # For intraday data, use time-based freshness check
                latest_db_timestamp = db_data["timestamp"].max()
                now = pd.Timestamp.now(tz="UTC")

                if interval == "1d":
                    # For daily data, check if we have data for today or yesterday
                    # Daily data timestamps are at market close (4 PM ET), so we compare dates
                    latest_db_date = latest_db_timestamp.date()
                    today_date = now.date()
                    yesterday_date = today_date - pd.Timedelta(days=1)

                    # If we have today's or yesterday's data, consider it fresh enough
                    # (yesterday's data is fine if markets haven't closed today yet)
                    if latest_db_date >= yesterday_date:
                        db_data_list.append(db_data)
                        # Don't log for every symbol to avoid spam, but could add verbose mode
                    else:
                        # Data is older than yesterday, fetch fresh data
                        logger.info(
                            "%s: DB data too old (latest: %s), fetching from yfinance",
                            symbol,
                            latest_db_date,
                        )
                        symbols_to_fetch.append(symbol)
                else:
                    # For intraday data, use time-based freshness check
                    time_diff_minutes = (now - latest_db_timestamp).total_seconds() / 60
                    if time_diff_minutes > FRESHNESS_TOLERANCE_MINUTES:
                        logger.info(
                            "%s: DB data stale (%.1f min old), fetching from yfinance",
                            symbol,
                            time_diff_minutes,
                        )
                        symbols_to_fetch.append(symbol)
                    else:
                        db_data_list.append(db_data)

        logger.info(
            "Using DB data for %d symbols, fetching %d symbols from yfinance",
            len(db_data_list),
            len(symbols_to_fetch),
        )

        # Download missing or stale symbols from yfinance
        yf_data_list = []
        if symbols_to_fetch:
            data = yf.download(symbols_to_fetch, interval=interval, period=period)

        if symbols_to_fetch and len(data) == 0:
            raise ValueError(
                f"No data found for symbols {symbols_to_fetch} with interval {interval} and period {period}"
            )

        # Process yfinance data if we fetched any
        if symbols_to_fetch:
            # Handle MultiIndex structure when multiple symbols are provided
            # yfinance returns: Level 0 = Attributes, Level 1 = Symbols (for multiple symbols)
            # For single symbol, it might not have MultiIndex
            if isinstance(data.columns, pd.MultiIndex):
                # After swaplevel: Level 0 = Symbols, Level 1 = Attributes
                data = data.swaplevel(axis=1)
            else:
                # Single symbol case - wrap in MultiIndex-like structure for consistent processing
                # Create a temporary structure to handle uniformly
                single_symbol = symbols_to_fetch[0] if len(symbols_to_fetch) == 1 else None
                if single_symbol:
                    # Add symbol level to columns
                    data.columns = pd.MultiIndex.from_product([[single_symbol], data.columns])
                    data = data.swaplevel(axis=1)

            for symbol in symbols_to_fetch:
                try:
                    # Check if symbol exists in the first level of MultiIndex columns
                    level_0_values = data.columns.get_level_values(0).unique()
                    if symbol in level_0_values:
                        sym_df = data[symbol].copy()
                        # Reset index to get Date/Datetime as column
                        sym_df = sym_df.reset_index()
                        # Add symbol column
                        sym_df["symbol"] = symbol

                        # Rename columns to lowercase
                        sym_df.columns = [col.lower() for col in sym_df.columns]

                        # Handle timestamp column
                        if "date" in sym_df.columns:
                            sym_df.rename(columns={"date": "timestamp"}, inplace=True)
                        elif "datetime" in sym_df.columns:
                            sym_df.rename(columns={"datetime": "timestamp"}, inplace=True)

                        # Ensure timestamp is datetime and timezone-aware (UTC)
                        if "timestamp" in sym_df.columns:
                            sym_df["timestamp"] = pd.to_datetime(sym_df["timestamp"])
                            sym_df["timestamp"] = ensure_utc_series(sym_df["timestamp"])

                        # Select and reorder columns
                        column_order = ["symbol", "timestamp", "open", "high", "low", "close", "volume"]
                        available_cols = [col for col in column_order if col in sym_df.columns]
                        sym_df = sym_df[available_cols]

                        # Merge with existing DB data if any
                        db_data_for_symbol = self.get_data_from_db(
                            symbol=symbol, interval=interval, start_date=start_date, end_date=end_date
                        )
                        merged = self._merge_db_and_yf(db_data_for_symbol, self._clean_yf_ohlcv(sym_df))
                        yf_data_list.append(merged)
                    else:
                        logger.warning("Symbol %s not found in downloaded data, skipping", symbol)
                        # Use DB data if available
                        db_data_for_symbol = self.get_data_from_db(
                            symbol=symbol, interval=interval, start_date=start_date, end_date=end_date
                        )
                        if not db_data_for_symbol.empty:
                            yf_data_list.append(db_data_for_symbol)
                        continue
                except Exception as e:
                    logger.warning("Error processing symbol %s: %s, skipping", symbol, e)
                    # Use DB data if available
                    db_data_for_symbol = self.get_data_from_db(
                        symbol=symbol, interval=interval, start_date=start_date, end_date=end_date
                    )
                    if not db_data_for_symbol.empty:
                        yf_data_list.append(db_data_for_symbol)
                    continue

        # Combine DB data and yfinance data
        all_data_list = db_data_list + yf_data_list

        if not all_data_list:
            raise ValueError("No valid data found for any of the provided symbols")

        # Combine all symbols into one DataFrame
        symbol_data = pd.concat(all_data_list, ignore_index=True)

        # Rename columns to lowercase to match getYFData format
        symbol_data.columns = [col.lower() for col in symbol_data.columns]

        # Handle timestamp column - yfinance uses 'Date' or 'Datetime' as index name
        if "date" in symbol_data.columns:
            symbol_data.rename(columns={"date": "timestamp"}, inplace=True)
        elif "datetime" in symbol_data.columns:
            symbol_data.rename(columns={"datetime": "timestamp"}, inplace=True)
        elif (
            "timestamp" not in symbol_data.columns
            and symbol_data.index.name
            and symbol_data.index.name.lower() in ["date", "datetime"]
        ):
            # Check if index has a name
            symbol_data = symbol_data.reset_index()
            symbol_data.rename(columns={symbol_data.columns[0]: "timestamp"}, inplace=True)

        # Ensure timestamp is datetime type and timezone-aware (UTC)
        if "timestamp" in symbol_data.columns:
            symbol_data["timestamp"] = pd.to_datetime(symbol_data["timestamp"])
            symbol_data["timestamp"] = ensure_utc_series(symbol_data["timestamp"])

        # Select and reorder columns to match expected format
        column_order = ["symbol", "timestamp", "open", "high", "low", "close", "volume"]
        # Only include columns that exist
        available_cols = [col for col in column_order if col in symbol_data.columns]
        symbol_data = symbol_data[available_cols]

        # Save each symbol's data to DB if requested.
        # Only save symbols that were fetched from yfinance (they might have new data).
        # NOTE: We deliberately avoid nesting get_db_session() here to prevent
        # "generator didn't stop" errors from the retrying context manager.
        if save_to_db and symbols_to_fetch:
            for symbol in symbols_to_fetch:
                # Get data for this symbol from the combined DataFrame
                symbol_df = symbol_data[symbol_data["symbol"] == symbol].copy()
                if symbol_df.empty:
                    continue
                # Ensure all required columns are present
                if not all(col in symbol_df.columns for col in REQUIRED_DATA_COLUMNS):
                    logger.warning("Missing required columns for %s, skipping DB save", symbol)
                    continue

                # Delegate duplicate / "only new rows" filtering + DB interaction
                # to add_pd_df_to_db(), which already:
                # - looks up the latest timestamp for the symbol
                # - filters to strictly newer rows
                # - uses a single get_db_session() context
                self.add_pd_df_to_db(symbol_df, interval=interval)

        if "symbol" in symbol_data.columns and symbol_data["symbol"].isin(AUD_SYMBOLS).any():
            fx_period = "5d" if interval == "1d" and period == "1d" else period
            fx = fetch_fx_history(self, interval=interval, period=fx_period)
            return convert_symbols_to_usd(symbol_data, fx)

        return symbol_data

    def convert_to_wide_format(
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
        if data_long.empty:
            return pd.DataFrame()

        # Convert to wide format: dates as index, symbols as columns
        df = data_long.pivot_table(index="timestamp", columns="symbol", values=value_column)

        # Handle missing values based on fill_method
        if fill_method == "forward" or fill_method == "both":
            df = df.ffill()
        if fill_method == "backward" or fill_method == "both":
            df = df.bfill()

        # Remove any columns that are all NaN
        df = df.dropna(axis=1, how="all")

        return df

    def add_pd_df_to_db(self, df: pd.DataFrame, interval: str = "1d") -> None:
        """
        Add DataFrame rows to database, skipping duplicates.

        Only inserts rows with timestamps newer than the latest stored for this
        (symbol, interval).

        `interval` is required for correctness, not bookkeeping: the high-water
        mark below used to be taken across all bar sizes for the symbol. For a
        symbol cached at 1m that mark is always minutes old, so every daily row
        looked "not newer" and was dropped — which is why ^XAU accumulated 74k
        one-minute rows and zero daily ones.

        Args:
            df: DataFrame with columns: symbol, timestamp, open, high, low, close, volume
            interval: Bar size these rows were fetched at (e.g. "1m", "1d")
        """
        validate_dataframe_columns(df)
        logger.info("Adding only missing %s DataFrame rows to DB", interval)
        symbol = df["symbol"].iloc[0]

        # Ensure timestamps are timezone-aware (UTC)
        df = df.copy()
        df["interval"] = interval
        df["timestamp"] = ensure_utc_series(pd.to_datetime(df["timestamp"]))

        # Step 1: Get latest timestamp for this (symbol, interval) via repository
        latest_ts_raw = self._repo.get_latest_timestamp(symbol, interval)
        if latest_ts_raw is not None:
            latest_ts = ensure_utc_timestamp(pd.Timestamp(latest_ts_raw))
            # Step 2: Filter DataFrame to only rows strictly newer than latest in DB
            df_new = df[df["timestamp"] > latest_ts]
        else:
            df_new = df

        if df_new.empty:
            logger.info("Rows to insert: 0")
            return

        # Drop any duplicate timestamps within this batch
        df_new = df_new.drop_duplicates(subset=["symbol", "interval", "timestamp"], keep="last")

        logger.info(f"Rows to insert: {len(df_new)}")

        # Step 3: Insert with ON CONFLICT DO NOTHING via repository
        columns = ["symbol", "interval", "timestamp", "open", "high", "low", "close", "volume"]

        # Ensure correct types before conversion
        df_new = df_new.copy()
        for col in ["open", "high", "low", "close", "volume"]:
            df_new[col] = df_new[col].astype(float)

        rows = df_new[columns].to_dict(orient="records")
        self._repo.bulk_insert_ohlcv(rows)

    def get_latest_price(self, symbol: str, cached_data: pd.DataFrame | None = None) -> float:
        """
        Get the latest price for a symbol, using TTL cache and checking DB first.

        Args:
            symbol: Trading symbol to get price for
            cached_data: Optional cached DataFrame to check first

        Returns:
            Latest price as float

        Raises:
            ValueError: If no price data is available
        """
        # Check TTL cache first
        cache_key = symbol
        if cache_key in _price_cache:
            return _price_cache[cache_key]

        # Option contracts price off chain snapshots (quote mid, or intrinsic
        # once expired), never off historic_data: an illiquid contract's last
        # 1-minute bar can be days old, and writing it back would file a stale
        # print as fresh.
        if options.is_option_symbol(symbol):
            price = options.option_price(symbol)
            _price_cache[cache_key] = price
            return price

        # Check DB first
        fresh_price: float | None = None
        now = pd.Timestamp.now(tz="UTC")
        with get_db_session() as session:
            latest = (
                session.query(HistoricData.close, HistoricData.timestamp)
                .filter_by(symbol=symbol)
                .order_by(HistoricData.timestamp.desc())
                .first()
            )

            if latest:
                latest_price = float(latest[0])
                latest_timestamp = ensure_utc_timestamp(pd.Timestamp(latest[1]))

                # Check if DB data is fresh enough (within tolerance)
                time_diff_minutes = (now - latest_timestamp).total_seconds() / 60
                if time_diff_minutes <= FRESHNESS_TOLERANCE_MINUTES:
                    fresh_price = latest_price

        if fresh_price is not None:
            if is_aud_symbol(symbol):
                fresh_price *= fetch_latest_fx_rate(self)
            # Cache and return
            _price_cache[cache_key] = fresh_price
            return fresh_price

        # Fallback to cached data if available and matches symbol.
        # AUD symbols ignore cached_data because callers may pass already-USD frames.
        if (
            not is_aud_symbol(symbol)
            and cached_data is not None
            and len(cached_data) > 0
            and symbol in cached_data["symbol"].values
        ):
            symbol_data = cached_data[cached_data["symbol"] == symbol]
            if len(symbol_data) > 0:
                price = float(symbol_data["close"].iloc[-1])
                _price_cache[cache_key] = price
                return price

        # Last resort: fetch from yfinance
        ticker = yf.Ticker(symbol)
        price_data = ticker.history(period="1d", interval="1m")
        if price_data.empty:
            raise ValueError(f"No price data found for {symbol}")
        price = float(price_data["Close"].iloc[-1])

        # Save to DB via addPdDFToDb (create a minimal DataFrame)
        # Get the latest row from the history
        latest_row = price_data.iloc[-1]
        price_df = pd.DataFrame(
            [
                {
                    "symbol": symbol,
                    "timestamp": price_data.index[-1],
                    "open": float(latest_row["Open"]),
                    "high": float(latest_row["High"]),
                    "low": float(latest_row["Low"]),
                    "close": float(latest_row["Close"]),
                    "volume": float(latest_row["Volume"]),
                }
            ]
        )
        # Ensure timestamp is timezone-aware
        price_df["timestamp"] = ensure_utc_series(pd.to_datetime(price_df["timestamp"]))
        # This row came from ticker.history(period="1d", interval="1m") above, so
        # it is a 1-minute bar and must not be filed as anything else.
        self.add_pd_df_to_db(price_df, interval="1m")

        # Convert AUD symbols to USD before caching/returning (DB stores AUD).
        if is_aud_symbol(symbol):
            price *= fetch_latest_fx_rate(self)

        # Cache and return
        _price_cache[cache_key] = price
        return price

    def get_latest_prices_batch(self, symbols: list[str]) -> dict[str, float]:
        """
        Get latest prices for multiple symbols in a single DB query.

        Args:
            symbols: List of trading symbols to get prices for

        Returns:
            Dictionary mapping symbol to latest price
        """
        if not symbols:
            return {}

        now = pd.Timestamp.now(tz="UTC")
        prices = {}

        fresh_prices: dict[str, float] = {}

        with get_db_session() as session:
            # Query latest prices for all symbols at once
            # Use a subquery to get the latest timestamp for each symbol, then join
            from sqlalchemy import func

            subquery = (
                session.query(HistoricData.symbol, func.max(HistoricData.timestamp).label("max_timestamp"))
                .filter(HistoricData.symbol.in_([s for s in symbols if not options.is_option_symbol(s)]))
                .group_by(HistoricData.symbol)
                .subquery()
            )

            results = (
                session.query(HistoricData.symbol, HistoricData.close, HistoricData.timestamp)
                .join(
                    subquery,
                    (HistoricData.symbol == subquery.c.symbol) & (HistoricData.timestamp == subquery.c.max_timestamp),
                )
                .all()
            )

            for symbol, close, timestamp in results:
                # Check freshness
                latest_timestamp = ensure_utc_timestamp(pd.Timestamp(timestamp))

                time_diff_minutes = (now - latest_timestamp).total_seconds() / 60
                if time_diff_minutes <= FRESHNESS_TOLERANCE_MINUTES:
                    fresh_prices[symbol] = float(close)

        if any(is_aud_symbol(s) for s in fresh_prices):
            fx_rate = fetch_latest_fx_rate(self)
            for symbol in list(fresh_prices):
                if is_aud_symbol(symbol):
                    fresh_prices[symbol] *= fx_rate

        for symbol, price in fresh_prices.items():
            prices[symbol] = price
            # Also update cache (USD)
            _price_cache[symbol] = price

        # For symbols not found in DB or with stale data, fallback to individual getLatestPrice
        for symbol in symbols:
            if symbol not in prices:
                try:
                    prices[symbol] = self.get_latest_price(symbol)
                except MissingFXError:
                    raise
                except Exception as e:
                    logger.warning(f"Could not get price for {symbol}: {e}")
                    # Leave it out of the dict

        return prices
