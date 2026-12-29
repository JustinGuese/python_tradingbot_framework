"""Crop-stress signals and hindsight crop knowledge for coffee and cocoa, scored against QQQ.
Needs prices.csv (date,COFFEE,COCOA,QQQ weekly closes), power.csv and ndvi.csv in the working directory."""
import pathlib
import numpy as np, pandas as pd
COST, BAND, LAG = 0.002, 0.5, pd.Timedelta(days=14)
px = pd.read_csv("prices.csv", index_col=0, parse_dates=True)
r = px.pct_change().dropna()
def stats(p, q=None):
    q = r.QQQ.reindex(p.index) if q is None else q
    beta = p.cov(q) / q.var(); e = p - beta * q; eq = (1 + p).cumprod()
    return dict(alpha=e.mean()*52, t=e.mean()/e.std()*np.sqrt(len(e)) if e.std() > 0 else 0, beta=beta,
                mdd=(eq/eq.cummax()-1).min(), cagr=eq.iloc[-1]**(52/len(p))-1)
def fmt(s): return f"alpha {s['alpha']:+6.1%}  t {s['t']:+5.2f}  beta {s['beta']:+.2f}  maxDD {s['mdd']:4.0%}  return/yr {s['cagr']:+6.1%}"
def net(pos, asset):
    return pos * r[asset] - COST * pos.diff().abs().fillna(pos.abs())
def placebo(pos, asset):
    """share of time-shifted copies of the same positions earning at least as much"""
    real = net(pos, asset).mean(); v = pos.values
    alt = [(np.roll(v, k) * r[asset].values - COST*np.abs(np.diff(np.roll(v, k), prepend=0))).mean() for k in range(52, len(v)-52)]
    return (1 + sum(a >= real for a in alt)) / (1 + len(alt))

# ---- monthly features, z-scored against PAST same-calendar-month values only
pw = pd.read_csv("power.csv", index_col=0, parse_dates=True)
nd = pd.read_csv("ndvi.csv", index_col=0, parse_dates=True)
mon = pw.resample("ME").mean()[pw.resample("ME").count() >= 25]
def pastz(s):
    out = pd.Series(np.nan, index=s.index)
    for m in range(1, 13):
        x = s[s.index.month == m]
        out[x.index] = (x - x.expanding(8).mean().shift()) / x.expanding(8).std().shift()
    return out
def features(m):
    roll = lambda s: s.rolling(3, min_periods=3).mean()
    f = pd.DataFrame({
        "dry (rain)": -pastz(roll(mon[f"{m}|PRECTOTCORR"])),
        "dry (soil moisture)": -pastz(roll(mon[f"{m}|GWETROOT"])),
        "heat (max temp)": pastz(roll(mon[f"{m}|T2M_MAX"])),
        "satellite NDVI loss": -pastz(roll(nd[m].reindex(mon.index))),
    })
    f["composite"] = f[["dry (rain)", "dry (soil moisture)", "heat (max temp)"]].mean(axis=1, skipna=False)
    return f
MARKETS = {"cocoa_westafrica": "COCOA", "coffee_brazil": "COFFEE", "coffee_vietnam": "COFFEE"}
def weekly_pos(monthly, asset):
    s = monthly.copy(); s.index = s.index + LAG          # known two weeks after month end
    p = s.reindex(r.index.union(s.index)).ffill().reindex(r.index)
    return p.shift(1).fillna(0)                           # trade at the next weekly close
def ridge(f, asset):
    """walk-forward: predict the next 3 months' return from the four features, past data only"""
    lv = px[asset].resample("ME").last()
    X = f[["dry (rain)", "dry (soil moisture)", "heat (max temp)", "satellite NDVI loss"]]
    y = (lv.shift(-4) / lv.shift(-1) - 1).reindex(X.index)
    out = pd.Series(0.0, index=X.index)
    for i in range(len(X)):
        tr = pd.concat([X, y.rename("y")], axis=1).iloc[:max(i-4, 0)].dropna()
        if len(tr) < 48 or X.iloc[i].isna().any(): continue
        A = tr[X.columns].values; A0 = A - A.mean(0); b = tr.y.values - tr.y.mean()
        w = np.linalg.solve(A0.T @ A0 + 10*np.eye(4), A0.T @ b)
        out.iloc[i] = np.sign(tr.y.mean() + (X.iloc[i].values - A.mean(0)) @ w)
    return out

print(f"prices {px.index[0].date()}..{px.index[-1].date()}")
print("QQQ buy&hold CAGR", f"{(px.QQQ.iloc[-1]/px.QQQ.iloc[0])**(52/len(r))-1:+.1%}")
for a in ("COCOA", "COFFEE"): print(f"hold {a:7s}", fmt(stats(r[a])))

print("\n=== weather / satellite signals (long on crop stress, short on benign, monthly)")
half = r.index[len(r)//2]; rows = []
for m, a in MARKETS.items():
    f = features(m)
    algos = {k: np.sign(f[k]).where(f[k].abs() > BAND, 0).where(f[k].notna(), 0) for k in f.columns}
    algos["walk-forward regression"] = ridge(f, a)
    for k, sig in algos.items():
        pos = weekly_pos(sig, a); s = net(pos, a); st = stats(s)
        rows.append(dict(market=m, method=k, alpha=st["alpha"], t=st["t"], beta=st["beta"], mdd=st["mdd"], cagr=st["cagr"],
                         a_h1=stats(s[:half])["alpha"], a_h2=stats(s[half:])["alpha"], placebo_p=placebo(pos, a)))
T = pd.DataFrame(rows)
print(T.to_string(index=False, formatters={**{c: "{:+.1%}".format for c in ("alpha","cagr","a_h1","a_h2","mdd")},
                                           **{c: "{:.2f}".format for c in ("t","beta","placebo_p")}}))

# ---- crop production: hindsight trading test and detection test
pr = pd.read_csv(pathlib.Path(__file__).with_name("production.csv"), index_col=0)
crops = {"cocoa_westafrica": (pr.civ_cocoa + pr.ghana_cocoa, "COCOA", 10, 1),
         "coffee_brazil": (pr.brazil_arabica, "COFFEE", 7, 7),   # season start month, weather window start month (year before)
         "coffee_vietnam": (pr.vietnam_coffee, "COFFEE", 10, 1)}
print("\n=== hindsight: know the crop vs its prior 3-season mean, hold 12 months (long if short crop)")
for lead, label in ((6, "6 months before season start"), (0, "at season start"), (-12, "after the season (news)")):
    print("--", label)
    for m, (p, a, start, _) in crops.items():
        chg = p / p.rolling(3).mean().shift() - 1
        pos = pd.Series(0.0, index=r.index)
        for y, c in chg.dropna().items():
            t0 = pd.Timestamp(year=int(y), month=start, day=1) - pd.DateOffset(months=lead)
            pos[(pos.index >= t0) & (pos.index < t0 + pd.DateOffset(months=12))] = -np.sign(c)
        print(f"  {m:17s}", fmt(stats(net(pos, a))), f" placebo p {placebo(pos, a):.2f}")

print("\n=== detection: did pre-harvest weather/NDVI point the right way for the crop?")
rng = np.random.default_rng(0)
for m, (p, a, start, wstart) in crops.items():
    f = features(m); chg = (p / p.rolling(3).mean().shift() - 1).dropna()
    for k in f.columns:
        x = {}
        for y in chg.index:
            t0 = pd.Timestamp(year=int(y) - (1 if wstart > 1 else 0), month=wstart, day=1)
            w = f[k][t0:t0 + pd.DateOffset(months=start - 1 if wstart == 1 else 12)].dropna()
            if len(w) >= 6: x[y] = w.mean()
        x = pd.Series(x); c = chg.reindex(x.index)
        rho = x.rank().corr(c.rank())
        perm = [x.rank().corr(pd.Series(rng.permutation(c.values), index=c.index).rank()) for _ in range(2000)]
        print(f"  {m:17s} {k:22s} n={len(x):2d}  rank corr {rho:+.2f} (useful if negative)  p {np.mean(np.array(perm) <= rho):.2f}")
