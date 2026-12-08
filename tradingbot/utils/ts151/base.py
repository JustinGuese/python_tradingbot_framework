"""Base class and context contract for TS151 strategy bots (PLAN-ts151.md S0)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, ClassVar

import numpy as np
import pandas as pd

from tradingbot.utils.botclass import Bot
from tradingbot.utils.cash_park import park_idle_cash
from tradingbot.utils.live_state import live_holdings
from tradingbot.utils.quantsmd_common import closes_frame
from tradingbot.utils.ts151 import universes
from tradingbot.utils.ts151.common import rebalance_due

logger = logging.getLogger(__name__)


class _ClosesBuffer:
    """Append-only wide close-price table equal to `closes_frame(datas, tickers)`.

    Why it exists: the backtester calls targetWeights once per bar with `datas` truncated at that
    bar. Rebuilding the wide frame each time is quadratic in history length. It was 82% of
    runtime, and hours for an S&P 500 universe.

    How it works: this keeps a growing NumPy array and, per call, reads only the rows each ticker
    gained (O(1) per ticker when the axis is already datetime64). `update` returns False when it
    cannot prove an append is equivalent, and the caller rebuilds from scratch. That happens when:
    - a ticker shrinks (a new run or another dataset), or grows by more than `MAX_STEP` rows;
    - a ticker gains or loses data entirely;
    - the row at a ticker's previously-last position no longer has the same timestamp and close
      (a different dataset of equal or greater length);
    - a new row is not strictly after the newest stored timestamp.
    `tests/test_ts151_base.py` pins `frame()` to `closes_frame` bar by bar.
    """

    MAX_STEP = 64

    def __init__(self, tickers: list[str] | tuple[str, ...], datas: dict[str, pd.DataFrame]):
        self.tickers = tuple(tickers)
        full = closes_frame(datas, list(self.tickers))
        self.cols = list(full.columns)
        self.col_pos = {c: i for i, c in enumerate(self.cols)}
        self.n = len(full)
        self.index_name = full.index.name
        self.ts = np.array(full.index.values)
        self.vals = np.array(full.to_numpy(dtype=float), dtype=float).reshape(self.n, len(self.cols))
        self.lens: dict[str, int] = {}
        self.anchors: dict[str, tuple[np.datetime64, float]] = {}
        for t in self.tickers:
            d = datas.get(t)
            if d is not None and not d.empty and "close" in d.columns:
                ax, cl = self._arrays(d)
                self.lens[t] = len(d)
                self.anchors[t] = (ax[-1], cl[-1])

    @staticmethod
    def _arrays(d: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
        """(tz-naive datetime64 axis, float closes) of a ticker frame; views when already datetime64."""
        axis = d["timestamp"] if "timestamp" in d.columns else d.index
        if axis.dtype.kind == "M" and getattr(axis.dtype, "tz", None) is None:
            ax = np.asarray(axis.to_numpy())
        else:
            idx = pd.DatetimeIndex(pd.to_datetime(axis))
            ax = (idx.tz_convert(None) if idx.tz is not None else idx).values
        return ax, np.asarray(d["close"].to_numpy(), dtype=float)

    @staticmethod
    def _same(ax: np.ndarray, cl: np.ndarray, i: int, anchor: tuple[np.datetime64, float]) -> bool:
        a_ts, a_cl = anchor
        return bool(ax[i] == a_ts) and (cl[i] == a_cl or (np.isnan(cl[i]) and np.isnan(a_cl)))

    def update(self, datas: dict[str, pd.DataFrame]) -> bool:
        if not self.cols:
            return False
        new: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        lens: dict[str, int] = {}
        anchors: dict[str, tuple[np.datetime64, float]] = {}
        for t in self.tickers:
            d = datas.get(t)
            if d is None or d.empty or "close" not in d.columns:
                if t in self.lens:
                    return False
                continue
            n, prev = len(d), self.lens.get(t)
            if prev is None or n < prev or n - prev > self.MAX_STEP:
                return False
            ax, cl = self._arrays(d)
            if not self._same(ax, cl, prev - 1, self.anchors[t]):
                return False
            if n == prev:
                continue
            ts, vals = ax[prev:], cl[prev:]
            lens[t] = n
            anchors[t] = (ax[-1], cl[-1])
            keep = ~np.isnan(vals)
            ts, vals = ts[keep], vals[keep]
            if not len(ts):
                continue
            if t not in self.col_pos:
                return False
            if len(np.unique(ts)) != len(ts):
                return False
            new[t] = (ts.astype(self.ts.dtype), vals)
        if new:
            union = np.unique(np.concatenate([ts for ts, _ in new.values()]))
            if self.n and union[0] <= self.ts[self.n - 1]:
                return False
            block = np.full((len(union), len(self.cols)), np.nan)
            for t, (ts, vals) in new.items():
                block[np.searchsorted(union, ts), self.col_pos[t]] = vals
            self._append(union, block)
        self.lens.update(lens)
        self.anchors.update(anchors)
        return True

    def _append(self, ts: np.ndarray, block: np.ndarray) -> None:
        need = self.n + len(ts)
        if need > len(self.ts):
            cap = max(need, 2 * len(self.ts), 256)
            grown_ts = np.empty(cap, dtype=self.ts.dtype)
            grown_ts[: self.n] = self.ts[: self.n]
            grown_vals = np.full((cap, len(self.cols)), np.nan)
            grown_vals[: self.n] = self.vals[: self.n]
            self.ts, self.vals = grown_ts, grown_vals
        self.ts[self.n : need] = ts
        self.vals[self.n : need] = block
        self.n = need

    def frame(self) -> pd.DataFrame:
        if not self.cols:
            return pd.DataFrame()
        return pd.DataFrame(
            self.vals[: self.n],
            index=pd.DatetimeIndex(self.ts[: self.n], name=self.index_name),
            columns=self.cols,
            copy=False,
        )


@dataclass(frozen=True)
class Ctx:
    """Evaluation context passed to a bot's signal() function."""

    closes: pd.DataFrame
    datas: dict[str, pd.DataFrame]
    as_of: pd.Timestamp | Any
    universe: list[str] | tuple[str, ...]
    bot: Any


class TS151Bot(Bot):
    """Base class for all TS151 strategy bots.

    Subclasses configure class attributes (BOT_NAME, DEFAULT_UNIVERSE, etc.)
    and implement signal(ctx) -> dict[str, float] | None.
    """

    BOT_NAME: str = "TS151Bot"
    DEFAULT_UNIVERSE: str | tuple[str, ...] = ()
    BENCHMARKS: tuple[str, ...] = ()
    ALLOW_SHORT: ClassVar[bool] = False
    MAX_GROSS: ClassVar[float] = 1.0
    BACKTEST_PERIOD: ClassVar[str | None] = "max"
    LIVE_PERIOD: ClassVar[str] = "3y"
    MIN_UNIVERSE_COVERAGE: ClassVar[float] = 1.0
    # Signals read prices only; indicators doubled the run time of S&P 500 bots
    LIVE_NEEDS_TA: ClassVar[bool] = False
    param_grid: ClassVar[dict[str, list[Any]] | None] = None
    NEEDS_DB: bool = False
    NEEDS_NETWORK: bool = False

    LONG_ONLY: ClassVar[bool] = False
    PARK_CASH: ClassVar[bool] = False
    DEFAULTS: ClassVar[dict[str, Any]] = {}

    def __init__(
        self,
        *,
        interval: str = "1d",
        period: str | None = None,
        rebalance: str = "M",
        universe: str | tuple[str, ...] | list[str] | None = None,
        long_only: bool | None = None,
        park_cash: bool | None = None,
        **params: Any,
    ):
        if long_only is None:
            long_only = getattr(self, "LONG_ONLY", not getattr(self, "ALLOW_SHORT", False))
        if park_cash is None:
            park_cash = getattr(self, "PARK_CASH", False)
        if period is None:
            period = getattr(self, "LIVE_PERIOD", "3y")

        # Merge params over class DEFAULTS and set attributes
        merged = dict(getattr(self, "DEFAULTS", {}))
        merged.update(params)
        for k, v in merged.items():
            setattr(self, k, v)

        # Resolve universe
        u_raw = universe if universe is not None else getattr(self, "DEFAULT_UNIVERSE", ())
        resolved_universe = universes.resolve(u_raw)
        self.universe = u_raw
        self.universe_list = list(resolved_universe)
        self.rebalance = rebalance
        self.long_only = bool(long_only)
        self.park_cash = bool(park_cash)

        benchmarks = list(getattr(self, "BENCHMARKS", ()))
        self.BENCHMARKS = tuple(benchmarks)

        tickers = list(dict.fromkeys(self.universe_list + benchmarks + (["SHV"] if self.park_cash else [])))

        # Pre-populate instance attributes for environments where Bot.__init__ is mocked
        self.tickers = tickers
        self.benchmark_tickers = benchmarks
        self.interval = interval
        self.period = period
        self.params = {
            "rebalance": rebalance,
            "universe": u_raw,
            "long_only": self.long_only,
            "park_cash": self.park_cash,
            **merged,
        }
        self.datas = getattr(self, "datas", {})

        bot_name = getattr(self, "BOT_NAME", type(self).__name__)
        super().__init__(
            bot_name,
            tickers=tickers,
            interval=interval,
            period=period,
            benchmark_tickers=benchmarks,
            rebalance=rebalance,
            universe=u_raw,
            long_only=self.long_only,
            park_cash=self.park_cash,
            **merged,
        )

        if self.ALLOW_SHORT and not self.long_only:
            self.SHORTABLE = tuple(self.universe_list)
        else:
            self.SHORTABLE = ()

    def _closes(self) -> pd.DataFrame:
        """`closes_frame(self.datas, self.tickers)`, maintained incrementally (`_ClosesBuffer`).

        Returns a view of the buffer; `targetWeights` copies it before handing it to `signal`.
        """
        buf = getattr(self, "_closes_buf", None)
        if buf is None or buf.tickers != tuple(self.tickers) or not buf.update(self.datas):
            buf = _ClosesBuffer(self.tickers, self.datas)
            self._closes_buf = buf
        return buf.frame()

    def targetWeights(self, rows: dict[str, pd.Series]) -> dict[str, float] | None:
        """Calculate target portfolio weights across the universe."""
        closes = self._closes()
        if closes.empty:
            return {}

        holdings = live_holdings(self, rows)
        is_flat = holdings is not None and not holdings

        # Gate: only rebalance when flat (initial build) or when rebalance is due
        if not is_flat and not rebalance_due(closes.index, self.rebalance):
            return None

        ctx = Ctx(
            closes=closes.copy(),  # signals may mutate; never hand out the buffer itself
            datas=self.datas,
            as_of=closes.index[-1],
            universe=self.universe_list,
            bot=self,
        )

        w = self.signal(ctx)
        if w is None:
            return None
        if not w:
            return {}

        # Long-only handling: drop negative weights and rescale positive weights
        if self.long_only:
            pos = {str(k): float(v) for k, v in w.items() if v > 0}
            if not pos:
                return {}
            orig_long_sum = sum(pos.values())
            target_sum = min(1.0, orig_long_sum)
            w = {k: float(v * (target_sum / orig_long_sum)) for k, v in pos.items()}

        # Idle cash parking into cash proxy ETF
        if self.park_cash and w:
            max_g = float(getattr(self, "MAX_GROSS", 1.0)) - 0.1
            w = park_idle_cash(w, proxy="SHV", max_gross=max_g)

        return w

    def signal(self, ctx: Ctx) -> dict[str, float] | None:
        """Strategy signal logic implemented by subclasses.

        Returns dict[str, float] of target weights, {} for flat/cash, or None for no rebalance.
        """
        raise NotImplementedError("Subclasses must implement signal(ctx)")
