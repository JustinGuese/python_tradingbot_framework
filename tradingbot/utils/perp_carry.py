"""
Equity-perp funding carry, simulated: long the stock, short the same shares as a
perp, collect hourly funding. Pure: no database, no network.

Sign convention: a positive funding rate means longs pay shorts, so the short
here receives rate x notional.

Pricing: the stock is marked at the perp price with the recorded premium taken
out (stock = perp / (1 + premium)), so both legs are priced at the same instant.
Positions are opened, closed and marked at 16:00 UTC on NYSE sessions, inside the
session in both daylight-saving regimes. Between those marks only the perp moves,
bar by bar, including nights and weekends, which is where the short liquidates.

Returns: `nav` is the money (idle cash earns T-bills). `excess_nav` compounds the
return over T-bills charged on the whole book, which is the number that says
whether the trade is worth doing.
"""

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from .market_calendar import is_session

# Hyperliquid's interest term (0.01% per 8h) times trade.xyz's 0.5 funding multiplier.
BASELINE_HOURLY = 0.0001 * 0.5 / 8
HOURS_PER_YEAR = 24 * 365
DECISION_HOUR_UTC = 16
BAR = np.timedelta64(4, "h")


@dataclass(frozen=True)
class CarryRules:
    entry_apr: float = 0.08  # enter when trailing funding, annualised, is at least this
    exit_apr: float = 0.04  # leave when it falls below this
    window_hours: int = 168  # trailing window for both
    min_hold_days: int = 7
    max_positions: int = 5
    leverage: float = 3.0  # on the perp leg; margin = notional / leverage
    rebalance_band: float = 0.10  # re-size when margin/notional drifts this far from 1/leverage
    perp_fee: float = 0.00045  # base taker; HIP-3 growth mode is lower (unverified)
    stock_fee: float = 0.00005
    slippage: float = 0.0002  # per leg, per trade
    transfer_delay_days: int = 2  # cash from the broker reaching the perp account
    min_daily_volume_usd: float = 5e6  # perp notional, trailing 7 days
    dividend_withholding: float = 0.15


@dataclass
class Position:
    coin: str
    entry: datetime
    qty: float
    margin: float  # perp account
    cash: float  # broker side
    perp: float  # last perp mark
    stock: float  # last stock mark
    last_bar_end: np.datetime64
    pending: list = field(default_factory=list)  # (arrival, usd) in transit to the perp account
    stock_pnl: float = 0.0
    perp_pnl: float = 0.0
    funding: float = 0.0
    baseline_funding: float = 0.0
    dividends: float = 0.0
    fees: float = 0.0
    liquidated: bool = False
    exit: datetime | None = None
    reason: str = ""

    def equity(self) -> float:
        return self.qty * (0.0 if self.exit else self.stock) + self.margin + self.cash + sum(a for _, a in self.pending)


@dataclass
class CarryResult:
    daily: pd.DataFrame
    positions: list[Position]
    liquidations: list[tuple[str, datetime, float]]  # coin, time, margin lost


class _Series:
    """One coin's data as arrays, for point-in-time lookups."""

    def __init__(self, funding: pd.DataFrame, candles: pd.DataFrame):
        f = funding.sort_index()
        # Stamps carry milliseconds of jitter; the payment belongs to the hour.
        self.f_ts = f.index.floor("h").values.astype("datetime64[ns]")
        self.rate = f["funding_rate"].to_numpy(float)
        self.premium = f["premium"].to_numpy(float)
        self.rate_sum = np.concatenate([[0.0], np.cumsum(self.rate)])
        c = candles.sort_index()
        self.end = c.index.values.astype("datetime64[ns]") + BAR
        self.high = c["high"].to_numpy(float)
        self.close = c["close"].to_numpy(float)
        self.usd_sum = np.concatenate([[0.0], np.cumsum(c["volume"].to_numpy(float) * self.close)])

    def quote(self, t: np.datetime64) -> tuple[float, float] | None:
        """(perp, stock) at `t`, or None when the data is stale."""
        i = np.searchsorted(self.end, t, side="right") - 1
        j = np.searchsorted(self.f_ts, t, side="right") - 1
        if i < 0 or j < 0 or t - self.end[i] > np.timedelta64(8, "h") or t - self.f_ts[j] > np.timedelta64(3, "h"):
            return None
        return self.close[i], self.close[i] / (1.0 + self.premium[j])

    def trailing_apr(self, t: np.datetime64, hours: int) -> float | None:
        """Mean funding over the `hours` stamped strictly before `t`, annualised."""
        hi = np.searchsorted(self.f_ts, t, side="left")
        lo = np.searchsorted(self.f_ts, t - np.timedelta64(hours, "h"), side="left")
        if hi - lo < 0.9 * hours:
            return None
        return (self.rate_sum[hi] - self.rate_sum[lo]) / (hi - lo) * HOURS_PER_YEAR

    def daily_volume(self, t: np.datetime64) -> float:
        hi = np.searchsorted(self.end, t, side="right")
        lo = np.searchsorted(self.end, t - np.timedelta64(7, "D"), side="right")
        return (self.usd_sum[hi] - self.usd_sum[lo]) / 7.0


def split_adjust(candles: pd.DataFrame, splits: pd.Series) -> tuple[pd.DataFrame, list]:
    """
    Rescale perp bars from before a stock split to the new share count, matching
    yfinance's adjusted dividends. The perp is rebased near, not always on, the
    ex-date, so the jump itself is searched for. Returns (candles, unmatched dates).
    """
    out = candles.sort_index().copy()
    unmatched = []
    for ex_date, ratio in splits.items():
        if out.empty or ratio == 1 or not out.index[0] < ex_date <= out.index[-1]:
            continue
        jump = out["close"].shift(1) / out["open"]
        near = jump[(jump.index >= ex_date - timedelta(days=5)) & (jump.index <= ex_date + timedelta(days=5))]
        hits = near[(near / ratio - 1).abs() < 0.15]
        if hits.empty:
            unmatched.append(ex_date)
            continue
        before = out.index < hits.index[0]
        out.loc[before, ["open", "high", "low", "close"]] /= ratio
        out.loc[before, "volume"] *= ratio
    return out, unmatched


def _decision_days(start: date, end: date) -> list[date]:
    return [d.date() for d in pd.date_range(start, end, freq="D") if is_session(d.date())]


def _advance(p: Position, s: _Series, until: np.datetime64, max_leverage: int, liquidations: list) -> None:
    """Walk the perp leg bar by bar up to `until`: transfers, liquidation, mark, funding."""
    first = np.searchsorted(s.end, p.last_bar_end, side="right")
    last = np.searchsorted(s.end, until, side="right")
    for i in range(first, last):
        end = s.end[i]
        arrived = [a for t, a in p.pending if t <= end]
        p.margin += sum(arrived)
        p.pending = [(t, a) for t, a in p.pending if t > end]
        if not p.liquidated:
            at_high = p.margin - p.qty * (s.high[i] - p.perp)
            if at_high < p.qty * s.high[i] / (2 * max_leverage):
                liquidations.append((p.coin, pd.Timestamp(end).to_pydatetime(), p.margin))
                p.perp_pnl -= p.margin
                p.margin = 0.0
                p.liquidated = True
        if not p.liquidated:
            move = -p.qty * (s.close[i] - p.perp)
            p.margin += move
            p.perp_pnl += move
            lo = np.searchsorted(s.f_ts, p.last_bar_end, side="right")
            hi = np.searchsorted(s.f_ts, end, side="right")
            for j in range(lo, hi):
                notional = p.qty * s.close[i] / (1.0 + s.premium[j])
                paid = s.rate[j] * notional
                p.margin += paid
                p.funding += paid
                p.baseline_funding += BASELINE_HOURLY * notional
        p.perp = s.close[i]
        p.last_bar_end = end


def _cost(rules: CarryRules, qty: float, stock: float, perp: float, hedge: bool = True) -> float:
    cost = abs(qty) * stock * (rules.stock_fee + rules.slippage)
    if hedge:
        cost += abs(qty) * perp * (rules.perp_fee + rules.slippage)
    return cost


def _close(p: Position, rules: CarryRules, when: datetime, reason: str) -> float:
    """Sell both legs and return the cash the position is worth."""
    cost = _cost(rules, p.qty, p.stock, p.perp, hedge=not p.liquidated)
    p.fees += cost
    p.cash += p.qty * p.stock - cost
    p.exit, p.reason = when, reason
    return p.equity()


def _rebalance(p: Position, rules: CarryRules, t: np.datetime64) -> None:
    """Re-size both legs so margin/notional is back at 1/leverage. Top-ups arrive late."""
    in_margin = p.margin + sum(a for _, a in p.pending)
    target = 1.0 / rules.leverage
    if abs(in_margin / (p.qty * p.perp) - target) <= rules.rebalance_band:
        return
    equity = p.qty * p.stock + in_margin + p.cash
    new_qty = equity / (p.stock + p.perp * target)
    if new_qty <= 0:
        return
    dq = new_qty - p.qty
    cost = _cost(rules, dq, p.stock, p.perp)
    p.fees += cost
    p.cash -= dq * p.stock + cost
    p.qty = new_qty
    delta = new_qty * p.perp * target - in_margin
    p.cash -= delta
    if delta > 0:
        p.pending.append((t + np.timedelta64(rules.transfer_delay_days, "D"), delta))
    else:
        p.margin += delta


def simulate(
    funding: dict[str, pd.DataFrame],
    candles: dict[str, pd.DataFrame],
    max_leverage: dict[str, int],
    dividends: dict[str, pd.Series],
    rf: pd.Series,
    rules: CarryRules,
    start: date,
    end: date,
    capital: float = 10_000.0,
    close_at_end: bool = True,
) -> CarryResult:
    """
    Run the carry over [start, end].

    funding: per coin, indexed by naive-UTC stamp: funding_rate (hourly), premium.
    candles: per coin, 4h bars indexed by bar open: open, high, low, close, volume.
    rf: T-bill yield (decimal) by date. Splits must already be applied (split_adjust).
    """
    series = {c: _Series(funding[c], candles[c]) for c in funding if c in candles and len(candles[c])}
    data_end = max((s.end[-1] for s in series.values()), default=None)
    days = [
        d
        for d in _decision_days(start, end)
        if data_end is not None and np.datetime64(datetime(d.year, d.month, d.day, DECISION_HOUR_UTC), "ns") <= data_end
    ]
    free, nav = capital, capital
    held: dict[str, Position] = {}
    closed: list[Position] = []
    liquidations: list = []
    rows = []
    previous_day = None
    excess_nav = capital

    for n, day in enumerate(days):
        when = datetime(day.year, day.month, day.day, DECISION_HOUR_UTC)
        t = np.datetime64(when, "ns")
        gap = (day - previous_day).days if previous_day else 0
        rate = rf[rf.index <= pd.Timestamp(day)]
        period_rf = (float(rate.iloc[-1]) if len(rate) else float(rf.iloc[0])) * gap / 365.0
        deployed = sum((p.equity() for p in held.values()), 0.0)
        free *= 1.0 + period_rf

        before = {c: (p.funding, p.baseline_funding, p.dividends, p.fees) for c, p in held.items()}
        before_price = sum((p.stock_pnl + p.perp_pnl for p in held.values()), 0.0)
        sold_today: set[str] = set()

        # Mark what is held.
        for coin, p in held.items():
            s = series[coin]
            _advance(p, s, t, max_leverage.get(coin, 10), liquidations)
            quote = s.quote(t)
            if quote:
                _, stock = quote
                p.stock_pnl += p.qty * (stock - p.stock)
                p.stock = stock
            div = dividends.get(coin)
            if div is not None and len(div) and previous_day:
                due = div[(div.index > pd.Timestamp(previous_day)) & (div.index <= pd.Timestamp(day))]
                amount = p.qty * float(due.sum()) * (1 - rules.dividend_withholding)
                p.cash += amount
                p.dividends += amount

        # Exits, then rebalances.
        last_day = close_at_end and n == len(days) - 1
        for coin in list(held):
            p = held[coin]
            trailing = series[coin].trailing_apr(t, rules.window_hours)
            if p.liquidated:
                reason = "liquidated"
            elif last_day:
                reason = "end"
            elif series[coin].quote(t) is None:
                reason = "no data"
            elif (day - p.entry.date()).days >= rules.min_hold_days and (trailing is None or trailing < rules.exit_apr):
                reason = "funding"
            else:
                _rebalance(p, rules, t)
                continue
            free += _close(p, rules, when, reason)
            closed.append(held.pop(coin))
            sold_today.add(coin)

        # Entries, best trailing funding first.
        opened: list[Position] = []
        if not last_day:
            candidates = []
            for coin, s in series.items():
                if coin in held or coin in sold_today or s.quote(t) is None:
                    continue
                trailing = s.trailing_apr(t, rules.window_hours)
                if trailing is None or trailing < rules.entry_apr:
                    continue
                if s.daily_volume(t) < rules.min_daily_volume_usd:
                    continue
                candidates.append((-trailing, coin))
            book = free + sum(p.equity() for p in held.values())
            for _, coin in sorted(candidates)[: max(rules.max_positions - len(held), 0)]:
                slot = min(book / rules.max_positions, free)
                if slot < 0.5 * book / rules.max_positions:
                    break
                perp, stock = series[coin].quote(t)
                notional = slot / (1.0 + 1.0 / rules.leverage)
                qty = notional / stock
                margin = qty * perp / rules.leverage
                cost = _cost(rules, qty, stock, perp)
                bar_end = series[coin].end[np.searchsorted(series[coin].end, t, side="right") - 1]
                p = Position(coin, when, qty, margin, slot - qty * stock - margin - cost, perp, stock, bar_end)
                p.fees = cost
                free -= slot
                held[coin] = p
                opened.append(p)

        # The day's flows.
        touched = list(held.values()) + [p for p in closed if p.exit == when]
        flows = np.zeros(4)
        for p in touched:
            old = (0.0, 0.0, 0.0, 0.0) if p in opened else before.get(p.coin, (0.0, 0.0, 0.0, 0.0))
            flows += np.array([p.funding, p.baseline_funding, p.dividends, p.fees]) - old
        price_pnl = sum((p.stock_pnl + p.perp_pnl for p in touched), 0.0) - before_price

        new_nav = free + sum(p.equity() for p in held.values())
        excess = new_nav / nav - 1.0 - period_rf
        excess_nav *= 1.0 + excess
        rows.append(
            {
                "date": pd.Timestamp(day),
                "nav": new_nav,
                "excess_return": excess,
                "excess_nav": excess_nav,
                "funding": flows[0],
                "baseline_funding": flows[1],
                "dividends": flows[2],
                "fees": flows[3],
                "basis_pnl": price_pnl,
                "rf_charge": deployed * period_rf,
                "n_positions": len(held),
            }
        )
        nav, previous_day = new_nav, day

    daily = pd.DataFrame(rows).set_index("date") if rows else pd.DataFrame()
    return CarryResult(daily, closed + list(held.values()), liquidations)


def after_tax_gmbh(positions: list[Position], rate: float = 0.30) -> dict[str, float]:
    """
    P&L of the positions after German corporate tax under two readings. BOTH ARE
    UNVERIFIED until a Steuerberater confirms them.

    separate: share gains 95% exempt and share losses not deductible (§8b KStG),
    perp P&L and funding netted in their own bucket (§15(4) EStG), dividends taxed.
    The netting ignores timing, so it is the kinder version of this reading.
    one_bucket: everything is ordinary income and nets against everything.
    """
    pre_tax = sum(p.stock_pnl + p.perp_pnl + p.funding + p.dividends - p.fees for p in positions)
    share_gains = sum(max(p.stock_pnl, 0.0) for p in positions)
    derivative = sum(p.perp_pnl + p.funding for p in positions)
    dividends = sum(p.dividends for p in positions)
    separate = rate * (0.05 * share_gains + max(derivative, 0.0) + dividends)
    return {
        "pre_tax": pre_tax,
        "after_tax_separate": pre_tax - separate,
        "after_tax_one_bucket": pre_tax - rate * max(pre_tax, 0.0),
    }
