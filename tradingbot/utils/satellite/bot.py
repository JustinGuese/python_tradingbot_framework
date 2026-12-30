"""Shared base class for point-in-time satellite-signal targetWeights bots.

Subclasses declare their DB name, universe, shortable tickers, ``RULE_KEY``
(into ``rules.RULE_SERIES``), and implement ``compute_weights(data, as_of)``.

Observations are loaded once per run via ``store.observation_history(...)`` and
sliced point-in-time on each bar via ``store.as_of_series(...)`` so backtests
never re-query the database per bar and never see revisions arriving after the
bar date.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, ClassVar

import numpy as np
import pandas as pd

from tradingbot.utils.botclass import Bot
from tradingbot.utils.satellite import rules, store

logger = logging.getLogger(__name__)


def bar_date(row: pd.Series) -> pd.Timestamp:
    """Extract a tz-naive normalized bar date from a live or backtest row.

    Live ``targetWeights`` runs pass ``df.iloc[-1]`` with a ``"timestamp"``
    column and integer RangeIndex label; backtests set ``"timestamp"`` as the
    DataFrame index so the date lives in ``row.name``.
    """
    if "timestamp" in row.index and pd.notna(row["timestamp"]):
        raw = row["timestamp"]
    else:
        raw = row.name
        if isinstance(raw, (int, np.integer, bool)):
            raise ValueError(f"Cannot determine bar date from integer row.name={raw!r} without 'timestamp' column")

    if raw is None or pd.isna(raw):
        raise ValueError("Cannot determine bar date from row")

    ts = pd.Timestamp(raw)
    if ts.tzinfo is not None:
        ts = ts.tz_convert("UTC").tz_localize(None)
    return ts.normalize()


class SatelliteBot(Bot):
    """Base class for the satellite-signal ``targetWeights`` bots."""

    BACKTEST_PERIOD: ClassVar[str | None] = "max"
    ALLOW_SHORT: ClassVar[bool] = True
    MAX_GROSS: ClassVar[float] = rules.MAX_GROSS
    # A book sized exactly at MAX_GROSS goes over it after costs or a small price
    # move, and the margin check then refuses the whole entry.
    TARGET_GROSS: ClassVar[float] = 0.95
    # The book shrinks (never grows) when its own recent volatility is above this.
    TARGET_VOL: ClassVar[float] = 0.20
    VOL_WINDOW: ClassVar[int] = 60
    LIVE_NEEDS_TA: ClassVar[bool] = False
    # First bar a backtest may use: where the signal (or a usable price) starts.
    MIN_BAR_DATE: ClassVar[str | None] = None

    BOT_NAME: ClassVar[str]
    UNIVERSE: ClassVar[tuple[str, ...]]
    SHORTABLE: ClassVar[tuple[str, ...]]
    RULE_KEY: ClassVar[str]

    def __init__(
        self,
        *,
        interval: str = "1d",
        period: str = "6mo",  # live needs VOL_WINDOW bars
        histories: Mapping[tuple[str, str, str], pd.DataFrame] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            self.BOT_NAME,
            tickers=list(self.UNIVERSE),
            interval=interval,
            period=period,
            **kwargs,
        )
        self._histories: dict[tuple[str, str, str], pd.DataFrame] | None = (
            dict(histories) if histories is not None else None
        )

    def getYFDataWithTA(self, *args: Any, **kwargs: Any) -> pd.DataFrame:
        df = super().getYFDataWithTA(*args, **kwargs)
        if self.MIN_BAR_DATE is None or df.empty:
            return df
        keep = pd.to_datetime(df["timestamp"], utc=True) >= pd.Timestamp(self.MIN_BAR_DATE, tz="UTC")
        return df[keep].reset_index(drop=True)

    def _required_series(self) -> tuple[tuple[str, str, str], ...]:
        return rules.RULE_SERIES[self.RULE_KEY]

    def _ensure_histories(self) -> dict[tuple[str, str, str], pd.DataFrame]:
        if self._histories is None:
            loaded: dict[tuple[str, str, str], pd.DataFrame] = {}
            for spec in self._required_series():
                source, region, variable = spec
                loaded[spec] = store.observation_history(source, region, variable)
            self._histories = loaded
        return self._histories

    def _data_as_of(self, as_of: pd.Timestamp) -> dict[str, pd.Series]:
        histories = self._ensure_histories()
        data: dict[str, pd.Series] = {}
        for spec in self._required_series():
            _source, region, variable = spec
            hist = histories.get(spec)
            if hist is None:
                continue
            data[rules.series_key(region, variable)] = store.as_of_series(hist, as_of, name=variable)
        return data

    def _resolve_as_of(self, rows: Mapping[str, pd.Series]) -> pd.Timestamp:
        dates = [bar_date(rows[t]) for t in self.tickers if t in rows]
        if not dates:
            dates = [bar_date(r) for r in rows.values()]
        return max(dates)

    def compute_weights(
        self,
        data: Mapping[str, pd.Series],
        as_of: pd.Timestamp,
    ) -> dict[str, float] | None:
        """Return target weights for ``as_of`` (``{}`` = flat, ``None`` = hold)."""
        raise NotImplementedError

    def targetWeights(self, rows: dict[str, pd.Series]) -> dict[str, float] | None:
        """Point-in-time target weights using cached satellite observation histories."""
        if not rows:
            return None
        as_of = self._resolve_as_of(rows)
        data = self._data_as_of(as_of)
        raw = self.compute_weights(data, as_of)
        if raw is None:
            return None
        if not raw:
            return {}

        allowed = set(self.tradeable_tickers)
        dropped = sorted(sym for sym in raw if sym not in allowed)
        if dropped:
            logger.warning("%s: dropping out-of-universe symbols %s", self.bot_name, dropped)
        filtered = {sym: float(w) for sym, w in raw.items() if sym in allowed}
        # Rules return weights of a fully invested book (gross <= 1).
        book = {sym: w * self.TARGET_GROSS for sym, w in rules.scale_to_gross(filtered).items()}
        scale = self._vol_scale(book)
        return {sym: w * scale for sym, w in book.items()}

    def _vol_scale(self, weights: Mapping[str, float]) -> float:
        """``min(1, TARGET_VOL / realised vol)`` of this book over the last VOL_WINDOW bars."""
        closes: dict[str, pd.Series] = {}
        for sym in weights:
            df = self.datas.get(sym)
            if df is None or len(df) == 0 or "close" not in df:
                return 1.0
            s = df.set_index("timestamp")["close"] if "timestamp" in df.columns else df["close"]
            closes[sym] = s[~s.index.duplicated(keep="last")].tail(self.VOL_WINDOW + 1)
        if not closes:
            return 1.0
        returns = pd.concat(closes, axis=1, sort=True).ffill().pct_change(fill_method=None).dropna()
        if len(returns) < self.VOL_WINDOW // 3:
            return 1.0
        book = sum(returns[sym] * w for sym, w in weights.items())
        vol = float(book.std() * np.sqrt(252))
        if not np.isfinite(vol) or vol <= self.TARGET_VOL:
            return 1.0
        return self.TARGET_VOL / vol
