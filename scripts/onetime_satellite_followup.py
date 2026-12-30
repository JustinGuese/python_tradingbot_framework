"""Follow-ups to the satellite paper bots (docs/backtests/satellite-paper-tests-2026-12.md).

    python scripts/onetime_satellite_followup.py          # coffee holdout and gas retune
    python scripts/onetime_satellite_followup.py outage   # outage-bot backtest and alert counts

Observations come from the database in POSTGRES_URI. The first mode can instead read
SQLite files (power.db, gefs.db) from SATELLITE_HISTORY_DIR. Writes nothing.

Coffee and gas use a simple daily simulator: the position known at the close of day d
earns d -> d+1, 5 bps per unit of turnover, 95% gross, 3% borrow. Alpha vs QQQ as in
CLAUDE.md.
"""

import itertools
import os
import sqlite3
import sys
from collections import Counter
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf

from tradingbot.utils.satellite import rules, store

GROSS, COST = 0.95, 0.0005


def series(db: str, source: str, region: str, variable: str) -> pd.Series:
    folder = os.environ.get("SATELLITE_HISTORY_DIR")
    if not folder:
        history = store.observation_history(source, region, variable)
        return store.as_of_series(history, pd.Timestamp.today(), name=variable)
    rows = sqlite3.connect(Path(folder) / db).execute(
        "select obs_date, value from satellite_observations where region=? and variable=? "
        "order by obs_date, arrival_date",
        (region, variable),
    )
    return pd.Series({pd.Timestamp(d): v for d, v in rows}, dtype=float).sort_index()


def close(ticker: str) -> pd.Series:
    s = yf.Ticker(ticker).history(period="max", auto_adjust=True)["Close"].dropna()
    s.index = s.index.tz_localize(None).normalize()
    return s


def stats(pos: pd.Series, px: pd.Series, qqq: pd.Series, start: str, end: str, borrow: float = 0.0) -> str:
    r = px.pct_change()
    held = pos.reindex(px.index).ffill().fillna(0.0).shift(1).fillna(0.0)
    net = held * r - COST * held.diff().abs().fillna(0.0) - borrow / 252 * (-held).clip(lower=0.0)
    df = pd.concat([net, qqq, held], axis=1, keys=["b", "q", "h"], sort=True).dropna().loc[start:end]
    beta = df.b.cov(df.q) / df.q.var()
    resid = df.b - beta * df.q
    eq = (1 + df.b).cumprod()
    return (
        f"alpha {resid.mean() * 252:+7.1%}  t {resid.mean() / resid.std() * np.sqrt(len(df)):+5.2f}  "
        f"beta {beta:+5.2f}  maxDD {(eq / eq.cummax() - 1).min():6.0%}  "
        f"long {(df.h > 0).mean():4.0%} short {(df.h < 0).mean():4.0%}"
    )


def coffee_brazil(qqq: pd.Series) -> None:
    # ---- coffee Brazil: the live rule, unchanged ----
    data = {
        rules.series_key("coffee_brazil", v): series("power.db", rules.POWER_SOURCE, "coffee_brazil", v)
        for v in rules.SOFTS_VARS
    }
    ticker = rules.SOFTS_TICKERS["coffee_brazil"]
    # the signal only changes when a new month becomes known (month end + 14 days)
    steps = pd.date_range("1999-12-01", "2026-12-29", freq="D")
    known = [d for d in steps if d.day == 15]
    sig = {}
    for d in known:
        w = rules.coffee_brazil_weights(data, d)
        if w is not None:
            sig[d] = GROSS * w.get(ticker, 0.0)
    sig = pd.Series(sig)
    kc, coff = close("KC=F"), close("COFF.L")
    print("KC=F from", kc.index[0].date(), "| signal from", sig.index[0].date())
    print("COFFEE BRAZIL, live rule on KC=F futures")
    for name, a, b in (
        ("2000-2009 (never tested)", "2000-01-01", "2009-12-31"),
        ("2010-2018", "2010-01-01", "2018-12-31"),
        ("2019-2026", "2019-02-01", "2026-12-29"),
        ("2000-2026 all", "2000-01-01", "2026-12-29"),
    ):
        print(f"  {name:26s} {stats(sig, kc, qqq, a, b)}")
    print("  holding KC=F 2000-2009     ", stats(pd.Series({kc.index[0]: GROSS}), kc, qqq, "2000-01-01", "2009-12-31"))
    print("  check: COFF.L 2019-2026    ", stats(sig, coff, qqq, "2019-02-01", "2026-12-29", borrow=0.03))


def gas(qqq: pd.Series) -> None:
    # ---- gas: walk-forward, select on 2013-2019, judge on 2020-2026 ----
    temp = series("power.db", rules.POWER_SOURCE, rules.GAS_WEATHER_REGION, rules.GAS_WEATHER_VAR)
    gefs = series("gefs.db", rules.GEFS_SOURCE, rules.GAS_WEATHER_REGION, rules.GAS_GEFS_WK2_VAR)
    gefs = gefs.groupby(level=0).last()
    ung = close("UNG")
    vol = ung.pct_change().rolling(20).std() * np.sqrt(252)
    TRAIN, TEST = ("2013-01-01", "2019-12-31"), ("2020-01-01", "2026-12-29")

    results = []
    for clim, bias in itertools.product((5, 10), (26, 52, 104)):
        rules.GAS_CLIM_WINDOW, rules.GAS_BIAS_WINDOW = clim, bias
        z = {}
        for fri in gefs.index:
            g = gefs.loc[:fri]
            t = temp.loc[: fri - pd.Timedelta(days=1)]  # reanalysis arrives 4 days late
            anom, _ = rules.gas_forecast_anom(t, g, as_of=fri + pd.Timedelta(days=3))
            sd = anom.expanding(rules.GAS_STD_MIN_PERIODS).std().shift()
            if fri in anom.index and np.isfinite(sd.get(fri, np.nan)):
                z[fri + pd.Timedelta(days=3)] = anom[fri] / sd[fri]  # held from Monday
        z = pd.Series(z).dropna()
        for band, target_vol in itertools.product((0.0, 0.25, 0.5, 1.0, 1.5), (None, 0.20)):
            pos = (np.sign(z) * (z.abs() > band)).reindex(ung.index).ffill().fillna(0.0) * GROSS
            if target_vol:
                pos = pos * (target_vol / vol).clip(upper=1.0).reindex(ung.index).fillna(0.0)
            r = ung.pct_change()
            net = pos.shift(1) * r - COST * pos.shift(1).diff().abs()
            df = pd.concat([net, qqq], axis=1, keys=["b", "q"], sort=True).dropna().loc[TRAIN[0] : TRAIN[1]]
            resid = df.b - df.b.cov(df.q) / df.q.var() * df.q
            train_t = resid.mean() / resid.std() * np.sqrt(len(df))
            results.append((train_t, clim, bias, band, target_vol, pos))

    results.sort(key=lambda x: -x[0])
    default = next(x for x in results if x[1:5] == (10, 52, 0.5, None))
    print("GAS, 60 variants ranked on 2013-2019")
    for label, row in [("live rules", default)] + [(f"train #{i + 1}", r) for i, r in enumerate(results[:5])]:
        _, clim, bias, band, tv, pos = row
        print(f"  {label:11s} clim={clim:2d} bias={bias:3d} band={band:4.2f} voltarget={tv}")
        print(f"      train {stats(pos, ung, qqq, *TRAIN, borrow=0.03)}")
        print(f"      test  {stats(pos, ung, qqq, *TEST, borrow=0.03)}")
    short = pd.Series({ung.index[0]: -GROSS})
    print("  control: always short UNG")
    print("      train", stats(short, ung, qqq, *TRAIN, borrow=0.03))
    print("      test ", stats(short, ung, qqq, *TEST, borrow=0.03))


def outage() -> None:
    from tradingbot.sat_outagebot import SatOutageBot
    from tradingbot.utils.backtest import _compute_alpha_metrics, backtest_bot
    from tradingbot.utils.market_calendar import sessions_between

    # Alerts are causal, so those of a truncated history are the full history's up to its
    # last day. Computing them once per site turns hours into minutes; checked below.
    _orig = rules.detect_outage_alerts
    _full = {}
    for _site in rules.OUTAGE_SITES:
        _h = store.observation_history("s5p", _site, rules.OUTAGE_NO2_VARIABLE)
        _s = store.as_of_series(_h, pd.Timestamp.today(), name=_site)
        _full[tuple(_s.iloc[:8])] = (_s, _orig(_s))

    def _fast(series, as_of=None):
        series = series if as_of is None else series.loc[series.index <= pd.Timestamp(as_of)]
        if series.empty:
            return []
        return [a for a in _full[tuple(series.iloc[:8])][1] if a <= series.index[-1].date()]

    for _s, _ in _full.values():
        for _cut in ("2020-06-15", "2022-03-01", "2024-11-20", "2026-09-30"):
            assert _fast(_s, _cut) == _orig(_s, as_of=pd.Timestamp(_cut)), (_s.name, _cut)
    print("alert shortcut verified")
    rules.detect_outage_alerts = _fast

    bot = SatOutageBot()
    res = backtest_bot(bot, save_to_db=False, save_results_to_db=False, record_trial=False, return_series=True)
    curve = res.pop("equity_curve")
    res.pop("buy_hold_curve")
    res.pop("trades")
    print("RESULT", {k: round(float(v), 4) if v is not None else None for k, v in res.items()})

    ts = [pd.Timestamp(p["t"]) for p in curve]
    vals = [p["v"] for p in curve]
    bench = yf.Ticker("QQQ").history(period="max")["Close"]
    print("WINDOW", ts[0].date(), ts[-1].date(), "bars", len(ts))
    span = bench[(bench.index.tz_localize(None) >= ts[0].tz_localize(None))]
    print("QQQ_CAGR", round((span.iloc[-1] / span.iloc[0]) ** (365.25 / (ts[-1] - ts[0]).days) - 1, 4))
    mid = len(ts) // 2
    for name, sl in (("ALL", slice(None)), ("H1", slice(0, mid)), ("H2", slice(mid, None))):
        m = _compute_alpha_metrics(vals[sl], ts[sl], bench, "1d")
        print(name, ts[sl][0].date(), ts[sl][-1].date(), {k: round(float(v), 4) for k, v in m.items()})

    per_year: Counter = Counter()
    alerts_by_site = {}
    for site in rules.OUTAGE_SITES:
        hist = store.observation_history("s5p", site, rules.OUTAGE_NO2_VARIABLE)
        series = store.as_of_series(hist, pd.Timestamp.today(), name=site)
        alerts = rules.detect_outage_alerts(series)
        alerts_by_site[site] = alerts
        per_year.update((site, a.year) for a in alerts if a.year >= 2020)
        print("SITE", site, "readings", len(series), "alerts_2020on", sum(a.year >= 2020 for a in alerts))
    years = sorted({y for _, y in per_year})
    print(
        "PER_SITE_YEAR",
        min(per_year[(s, y)] for s in rules.OUTAGE_SITES for y in years),
        max(per_year.values()),
        round(sum(per_year.values()) / (len(rules.OUTAGE_SITES) * len(years)), 2),
    )
    all_alerts = [a for v in alerts_by_site.values() for a in v]
    active = sum(any(0 <= sessions_between(a, t.date()) < rules.OUTAGE_HOLD_SESSIONS for a in all_alerts) for t in ts)
    print("IN_MARKET", round(active / len(ts), 3))


if __name__ == "__main__":
    if sys.argv[1:] == ["outage"]:
        outage()
    else:
        qqq_returns = close("QQQ").pct_change()
        coffee_brazil(qqq_returns)
        gas(qqq_returns)
