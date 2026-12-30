"""The 2026-12-30 search for satellite rules with positive alpha, and its shuffled-weather control.

    SATELLITE_HISTORY_DIR=~/satellite-history python scripts/onetime_satellite_search.py cocoa
    # cocoa | vietnam | cattle | almond | gas

Reads power.db and gefs.db (SQLite copies of satellite_observations) and downloads
prices. Writes nothing. This is a search until something passes, so read its winners
against the shuffled-weather runs it prints, not on their own
(docs/backtests/satellite-paper-tests-2026-12.md).
"""

import itertools
import os
import sqlite3
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf

from tradingbot.utils.satellite import rules

H = Path(os.environ.get("SATELLITE_HISTORY_DIR", "~/satellite-history")).expanduser()
GROSS, COST, BORROW = 0.95, 0.0005, 0.03
TICKERS = ("QQQ", "COCO.L", "CC=F", "COFF.L", "KC=F", "ELD.AX", "AAC.AX", "SHV.AX", "JBSS", "UNG", "AUDUSD=X", "^AXJO")


def _download(ticker):
    s = yf.Ticker(ticker).history(period="max", auto_adjust=True)["Close"].dropna()
    s.index = s.index.tz_localize(None).normalize()
    return s[~s.index.duplicated(keep="last")]


raw = {t: _download(t) for t in TICKERS}
cal = raw["QQQ"].index[raw["QQQ"].index >= "1999-04-01"]
fx = raw["AUDUSD=X"]


def px(t):
    s = raw[t]
    if t in ("ELD.AX", "AAC.AX", "SHV.AX", "^AXJO"):
        s = (s * fx.reindex(s.index, method="ffill")).dropna()
    return s.reindex(cal.union(s.index)).ffill().reindex(cal)


qqq = px("QQQ").pct_change()


def series(db, region, var):
    rows = sqlite3.connect(H / db).execute(
        "select obs_date, value from satellite_observations where region=? and variable=? "
        "order by obs_date, arrival_date",
        (region, var),
    )
    return pd.Series({pd.Timestamp(d): v for d, v in rows}, dtype=float).sort_index()


# ---------- softs features ----------
def softs_m(region):
    d = {v: rules.monthly_mean(series("power.db", region, v)) for v in rules.SOFTS_VARS}
    idx = d["PRECTOTCORR"].index.union(d["GWETROOT"].index).union(d["T2M_MAX"].index)
    return pd.DataFrame(d).reindex(idx)


def feats(m, roll):
    r = m.rolling(roll, min_periods=roll).mean()
    f = pd.DataFrame(
        {"rain": -rules.pastz(r.PRECTOTCORR), "soil": -rules.pastz(r.GWETROOT), "heat": rules.pastz(r.T2M_MAX)}
    )
    f["comp"] = f[["rain", "soil", "heat"]].mean(axis=1, skipna=False)
    return f


rng = np.random.default_rng(7)
NPL = 20
C = cal
N = len(C)
q = qqq.fillna(0).to_numpy()


def arr(sig):  # dated signal -> value in force at each close
    sig = sig.sort_index()
    i = np.searchsorted(sig.index.values, C.values, side="right") - 1
    v = sig.to_numpy(float)
    return np.where(i >= 0, np.nan_to_num(v[np.clip(i, 0, None)]), 0.0)


R = {}
A = {}
for t in ("COCO.L", "CC=F", "COFF.L", "KC=F", "ELD.AX", "AAC.AX", "SHV.AX", "JBSS", "UNG", "^AXJO"):
    p = px(t)
    A[t] = p.notna().to_numpy()
    R[t] = p.pct_change(fill_method=None).fillna(0).to_numpy()


def mask(a, b):
    return (a <= C) & (b >= C)


def ev(legs, m):
    n = np.zeros(N)
    for t, w in legs:
        h = np.empty(N)
        h[0] = 0
        h[1:] = w[:-1]
        h *= A[t]
        n += h * R[t] - COST * np.abs(np.diff(h, prepend=0)) - BORROW / 252 * np.maximum(-h, 0)
    y = n[m]
    x = q[m]
    beta = np.cov(y, x)[0, 1] / x.var(ddof=1)
    r = y - beta * x
    sd = r.std(ddof=1)
    return (r.mean() * 252, r.mean() / sd * np.sqrt(len(r)) if sd > 0 else 0.0)


def search(grid_keys, grid, build, windows):
    out = []
    for combo in itertools.product(*grid):
        p = dict(zip(grid_keys, combo, strict=False))
        legs_tr, legs_te = build(p)
        a = ev(legs_tr, windows[0])
        b = ev(legs_te, windows[1])
        out.append((p, a, b))
    return out


# the rule each bot now runs, as a point of the grid below
SHIPPED = {
    "COCOA": ("extreme rain", 12, 0, 0.5, 1, "long", "none", "Nov-Apr"),
    "VIETNAM": ("heat", 3, 6, 0.0, 1, "long", "none", "Nov-Apr"),
    "CATTLE": ("change", 6, 2, 0.0, 1, "long", "both", "none"),
    "ALMOND": ((2, 3), 1.0, 1, "both", "Apr-Aug", "short crop only"),
    "GAS": ("week1 level", 0.5, 1, -1.0, "Nov-Mar", "full", "none"),
}


def weaker_t(r):
    return min(r[1][1], r[2][1])


def select(grid, res):
    """The pick: positive in both periods, economic sign if any, best weaker t plus neighbours."""
    score = {tuple(r[0].values()): weaker_t(r) for r in res}

    def plateau(r):
        k = tuple(r[0].values())
        return np.mean([score[(*k[:i], v, *k[i + 1 :])] for i, vals in enumerate(grid) for v in vals if v != k[i]])

    passed = [r for r in res if r[1][0] > 0 and r[2][0] > 0]
    pool = [r for r in passed if r[0].get("sign", 1) == 1] or passed
    return passed, max(pool, key=lambda r: weaker_t(r) + plateau(r), default=None)


def report(name, keys, grid, real, placebo):
    passed, pick = select(grid, real)
    shipped = next(r for r in real if tuple(r[0].values()) == SHIPPED[name])
    shuffled = [select(grid, r) for r in placebo]
    picks = [weaker_t(p) if p else 0.0 for _, p in shuffled]
    best = max(map(weaker_t, passed), default=0.0)
    shuffled_best = [max(map(weaker_t, ps), default=0.0) for ps, _ in shuffled]
    print(f"\n===== {name}: {len(real)} variants, {len(passed)} positive in both periods")
    print(
        f"  best of the whole grid: weaker t {best:+.2f}, shuffles at least as good {np.mean([b >= best for b in shuffled_best]):.0%}"
    )
    print(
        f"  automatic pick: weaker t {weaker_t(pick):+.2f}, shuffled picks at least as good {np.mean([b >= weaker_t(pick) for b in picks]):.0%}"
    )
    print(
        f"  SHIPPED rule: older {shipped[1][0]:+.1%} t {shipped[1][1]:+.2f} | newer {shipped[2][0]:+.1%} t {shipped[2][1]:+.2f}"
    )
    print(
        f"  shuffled picks median {np.median(picks):+.2f}; at least as good as SHIPPED {np.mean([b >= weaker_t(shipped) for b in picks]):.0%}"
    )


# ---------- softs ----------
def softs(name, region, fut, etc, train, test):
    base = {v: series("power.db", region, v) for v in rules.SOFTS_VARS}
    mom = {
        (t, k): np.nan_to_num(np.sign(px(t).pct_change(k, fill_method=None)).to_numpy())
        for t in (fut, etc)
        for k in (63, 252)
    }
    month = C.month.to_numpy()
    keys = ["feature", "roll", "lag", "band", "sign", "side", "gate", "season"]
    grid = [
        ["comp", "rain", "soil", "heat", "extreme rain"],
        [1, 3, 6, 12],
        [0, 3, 6, 9, 12],
        [0.0, 0.5, 1.0],
        [1, -1],
        ["both", "long", "short"],
        ["none", "with 3m trend", "with 12m trend", "against 12m trend"],
        ["all", "May-Oct", "Nov-Apr"],
    ]

    def once(data):
        m = pd.DataFrame({v: rules.monthly_mean(s) for v, s in data.items()})
        F = {r: feats(m, r) for r in grid[1]}
        cache = {}

        def raw_sig(p):
            k = (p["feature"], p["roll"], p["lag"], p["band"])
            if k not in cache:
                z = F[p["roll"]]["rain" if p["feature"] == "extreme rain" else p["feature"]]
                if p["feature"] == "extreme rain":
                    z = z.abs()
                z = z.dropna()
                d = (z.index + p["lag"]).to_timestamp(how="end").normalize() + pd.Timedelta(days=14)
                cache[k] = arr(pd.Series(np.where(z.abs() > p["band"], np.sign(z), 0.0), index=d))
            return cache[k]

        def build(p):
            w = raw_sig(p) * p["sign"]
            if p["side"] == "long":
                w = np.maximum(w, 0)
            elif p["side"] == "short":
                w = np.minimum(w, 0)
            if p["season"] != "all":
                w = w * (((month >= 5) & (month <= 10)) == (p["season"] == "May-Oct"))
            out = []
            for t in (fut, etc):
                v = w
                if p["gate"] != "none":
                    mm = mom[(t, 63 if "3m" in p["gate"] else 252)] * (-1 if p["gate"].startswith("against") else 1)
                    v = np.where(np.sign(w) == mm, w, 0.0)
                out.append([(t, GROSS * v)])
            return out

        return search(keys, grid, build, (mask(*train), mask(*test)))

    real = once(base)
    pl = []
    for _ in range(NPL):
        idx = base["PRECTOTCORR"].index
        yrs = np.array(sorted(set(idx.year) - {2026}))
        perm = dict(zip(yrs, rng.permutation(yrs), strict=False))

        def sh(s, perm=perm):
            look = {y: {(d.month, d.day): v for d, v in g.items()} for y, g in s.groupby(s.index.year)}
            return pd.Series(
                [look[perm.get(d.year, d.year)].get((d.month, d.day), np.nan) for d in s.index], index=s.index
            )

        pl.append(once({v: sh(s) for v, s in base.items()}))
    report(name, keys, grid, real, pl)


# ---------- cattle ----------
def cattle():
    mon = rules.monthly_mean(series("power.db", "cattle_au", "GWETROOT"))
    keys = ["kind", "roll", "delay", "band", "sign", "side", "legs", "hedge"]
    grid = [
        ["level", "change"],
        [3, 6, 12],
        [2, 6, 9, 12],
        [0.0, 0.5, 1.0],
        [1, -1],
        ["both", "long", "short"],
        ["both", "ELD", "AAC"],
        ["none", "ASX"],
    ]

    def once(mm):
        Z = {r: rules.pastz(mm.rolling(r).mean()) for r in grid[1]}
        cache = {}

        def raw_sig(p):
            k = (p["kind"], p["roll"], p["delay"], p["band"])
            if k not in cache:
                z = Z[p["roll"]]
                if p["kind"] == "change":
                    z = z - z.shift(6)
                z = z.dropna()
                d = (z.index + p["delay"]).to_timestamp()
                cache[k] = arr(pd.Series(np.where(z.abs() > p["band"], np.sign(z), 0.0), index=d))
            return cache[k]

        def build(p):
            w = raw_sig(p) * p["sign"]
            if p["side"] == "long":
                w = np.maximum(w, 0)
            elif p["side"] == "short":
                w = np.minimum(w, 0)
            w = w * GROSS
            tks = ["ELD.AX", "AAC.AX"] if p["legs"] == "both" else [p["legs"] + ".AX"]
            if p["hedge"] == "ASX":
                legs = [(t, w * 0.5 / len(tks)) for t in tks] + [("^AXJO", -w * 0.5)]
            else:
                legs = [(t, w / len(tks)) for t in tks]
            return legs, legs

        return search(keys, grid, build, (mask("2006-06-01", "2016-12-31"), mask("2017-01-01", "2026-12-29")))

    real = once(mon)

    def sh(s):
        yrs = np.array(sorted(set(s.index.year) - {2026}))
        perm = dict(zip(yrs, rng.permutation(yrs), strict=False))
        return pd.Series(
            [s.get(pd.Period(year=perm.get(p.year, p.year), month=p.month, freq="M"), np.nan) for p in s.index],
            index=s.index,
        )

    report("CATTLE", keys, grid, real, [once(sh(mon)) for _ in range(NPL)])


# ---------- almonds ----------
def almond():
    alm = rules.load_almonds_truth()
    anom = rules.trend_anom(alm, k=rules.ALMOND_TREND_K, min_past=rules.ALMOND_TREND_MIN)
    data = {rules.series_key("almond_ca", v): series("power.db", "almond_ca", v) for v in rules.ALMOND_VARS}
    F = rules.almond_features(data, range(1995, 2027))
    cols = list(F.columns)
    subsets = [c for n in (1, 2, 3, 4) for c in itertools.combinations(range(4), n)]
    keys = ["features", "lam", "sign", "legs", "months", "side"]
    grid = [
        subsets,
        [1.0, 3.0, 10.0],
        [1, -1],
        ["both", "JBSS", "SHV"],
        ["Apr-Mar", "Apr-Aug", "Sep-Mar"],
        ["both", "big crop only", "short crop only"],
    ]
    PRED = {
        (s, lam): rules.walk_forward(F[[cols[i] for i in s]], anom, first=8, lam=lam, years=range(2013, 2027))
        for s in subsets
        for lam in grid[1]
    }
    month = C.month.to_numpy()

    def once(pred):
        cache = {}

        def build(p):
            k = (p["features"], p["lam"])
            if k not in cache:
                v = pred[k]
                cache[k] = arr(pd.Series(np.sign(v.to_numpy()), index=[pd.Timestamp(y, 4, 10) for y in v.index]))
            w = cache[k] * p["sign"]
            if p["side"] == "big crop only":
                w = np.where(cache[k] > 0, w, 0)
            elif p["side"] == "short crop only":
                w = np.where(cache[k] < 0, w, 0)
            if p["months"] == "Apr-Aug":
                w = w * ((month >= 4) & (month <= 8))
            elif p["months"] == "Sep-Mar":
                w = w * ~((month >= 4) & (month <= 8))
            w = w * GROSS
            legs = (
                [("SHV.AX", -0.5 * w), ("JBSS", 0.5 * w)]
                if p["legs"] == "both"
                else ([("JBSS", w)] if p["legs"] == "JBSS" else [("SHV.AX", -w)])
            )
            return legs, legs

        return search(keys, grid, build, (mask("2013-04-10", "2019-12-31"), mask("2020-01-01", "2026-12-29")))

    real = once(PRED)
    pl = []
    for _ in range(NPL):
        perm = rng.permutation(14)
        pl.append(once({k: pd.Series(v.to_numpy()[perm[: len(v)] % len(v)], index=v.index) for k, v in PRED.items()}))
    report("ALMOND", keys, grid, real, pl)


# ---------- gas ----------
def gas():
    temp = series("power.db", rules.GAS_WEATHER_REGION, rules.GAS_WEATHER_VAR)
    g1 = series("gefs.db", rules.GAS_WEATHER_REGION, "wk1").groupby(level=0).last()
    g2 = series("gefs.db", rules.GAS_WEATHER_REGION, "wk2").groupby(level=0).last()

    def zs(g, ahead):
        out = {}
        for fri in g.index:
            an, _ = rules.gas_forecast_anom(
                temp.loc[: fri - pd.Timedelta(days=1)], g.loc[:fri], ahead=ahead, as_of=fri + pd.Timedelta(days=3)
            )
            sd = an.expanding(rules.GAS_STD_MIN_PERIODS).std().shift()
            if fri in an.index and np.isfinite(sd.get(fri, np.nan)):
                out[fri + pd.Timedelta(days=3)] = an[fri] / sd[fri]
        return pd.Series(out).dropna()

    rev = (g1 - g2.reindex(g1.index - pd.Timedelta(days=7)).set_axis(g1.index)).dropna()
    rev = rev - rev.rolling(52, min_periods=8).mean().shift()
    zr = (rev / rev.expanding(26).std().shift()).dropna()
    zr.index = zr.index + pd.Timedelta(days=3)
    Z = {"week2 level": zs(g2, 2), "week1 level": zs(g1, 1), "revision": zr}
    month = C.month.to_numpy()
    vol = px("UNG").pct_change(fill_method=None).rolling(20).std().to_numpy() * np.sqrt(252)
    vt = np.nan_to_num(np.minimum(0.2 / vol, 1.0))
    mom = np.nan_to_num(np.sign(px("UNG").pct_change(63, fill_method=None)).to_numpy())
    keys = ["signal", "band", "sign", "bias", "months", "size", "gate"]
    grid = [
        list(Z),
        [0.0, 0.25, 0.5, 1.0, 1.5],
        [1, -1],
        [0.0, -0.5, -1.0],
        ["all", "Nov-Mar", "Jun-Aug", "Nov-Mar+Jun-Aug"],
        ["full", "vol 20%"],
        ["none", "with 3m trend"],
    ]

    def once(Zs):
        cache = {}

        def build(p):
            k = (p["signal"], p["band"])
            if k not in cache:
                z = Zs[p["signal"]]
                cache[k] = arr(pd.Series(np.where(z.abs() > p["band"], np.sign(z), 0.0), index=z.index))
            w = cache[k] * p["sign"]
            w = np.clip(w + p["bias"], -1, 1)
            win = (month >= 11) | (month <= 3)
            summ = (month >= 6) & (month <= 8)
            if p["months"] == "Nov-Mar":
                w = w * win
            elif p["months"] == "Jun-Aug":
                w = w * summ
            elif p["months"] != "all":
                w = w * (win | summ)
            if p["gate"] != "none":
                w = np.where(np.sign(w) == mom, w, 0.0)
            w = w * GROSS * (vt if p["size"] == "vol 20%" else 1.0)
            return [("UNG", w)], [("UNG", w)]

        return search(keys, grid, build, (mask("2013-01-01", "2019-12-31"), mask("2020-01-01", "2026-12-29")))

    real = once(Z)

    def sh(z):
        yrs = np.array(sorted(set(z.index.year)))
        perm = dict(zip(yrs, rng.permutation(yrs), strict=False))
        wk = {(d.year, d.isocalendar().week): v for d, v in z.items()}
        return pd.Series([wk.get((perm[d.year], d.isocalendar().week), 0.0) for d in z.index], index=z.index)

    report("GAS", keys, grid, real, [once({k: sh(v) for k, v in Z.items()}) for _ in range(NPL)])


which = sys.argv[1]
if which == "cocoa":
    softs("COCOA", "cocoa_westafrica", "CC=F", "COCO.L", ("2000-06-01", "2015-12-31"), ("2016-01-01", "2026-12-29"))
elif which == "vietnam":
    softs("VIETNAM", "coffee_vietnam", "KC=F", "COFF.L", ("2000-06-01", "2018-12-31"), ("2019-02-01", "2026-12-29"))
elif which == "cattle":
    cattle()
elif which == "almond":
    almond()
else:
    gas()
