"""Robustness of the Brazil coffee result and concentration of the cocoa hindsight result."""
import numpy as np, pandas as pd, itertools
import pathlib
src = (pathlib.Path(__file__).parent / "analyze.py").read_text()
exec(src.split('print(f"prices')[0])
half = r.index[len(r)//2]; pr = pd.read_csv(pathlib.Path(__file__).with_name("production.csv"), index_col=0)
def z(s, years):          # past same-month values only; years=None -> all history
    out = pd.Series(np.nan, index=s.index)
    for m in range(1, 13):
        x = s[s.index.month == m]
        base = x.expanding(8) if years is None else x.rolling(years, min_periods=8)
        out[x.index] = (x - base.mean().shift()) / base.std().shift()
    return out
rows = []
for window, band, lag, clim, kind in itertools.product((1, 3, 6), (0.0, 0.5, 1.0), (14, 45), (None, 10), ("heat", "composite")):
    c = "coffee_brazil"; roll = lambda v: mon[f"{c}|{v}"].rolling(window).mean()
    f = z(roll("T2M_MAX"), clim)
    if kind == "composite": f = (f - z(roll("PRECTOTCORR"), clim) - z(roll("GWETROOT"), clim)) / 3
    sig = np.sign(f).where(f.abs() > band, 0)
    LAG = pd.Timedelta(days=lag); pos = weekly_pos(sig, "COFFEE"); s = net(pos, "COFFEE"); st = stats(s)
    rows.append(dict(kind=kind, clim="all history" if clim is None else "rolling 10y", alpha=st["alpha"], t=st["t"],
                     h1=stats(s[:half])["alpha"], h2=stats(s[half:])["alpha"],
                     long2=(pos[half:] > 0).mean(), short2=(pos[half:] < 0).mean()))
R = pd.DataFrame(rows)
g = R.groupby(["kind", "clim"])
print(g[["alpha", "t", "h1", "h2", "long2", "short2"]].median().round(3).to_string())
print(g.t.agg(["min", "max", "count"]).round(2).to_string())
print("share of all variants with t>=2:", (R.t >= 2).mean().round(3), "| with positive alpha in both halves:", ((R.h1 > 0) & (R.h2 > 0)).mean().round(2))

p = pr.civ_cocoa + pr.ghana_cocoa; chg = (p / p.rolling(3).mean().shift() - 1).dropna()
pos = pd.Series(0.0, index=r.index)
for y, ch in chg.items():
    t0 = pd.Timestamp(year=int(y), month=10, day=1) - pd.DateOffset(months=6)
    pos[(pos.index >= t0) & (pos.index < t0 + pd.DateOffset(months=12))] = -np.sign(ch)
s = net(pos, "COCOA")
print("\ncocoa hindsight (6m early): halves", f"{stats(s[:half])['alpha']:+.1%} / {stats(s[half:])['alpha']:+.1%}")
ex = s[(s.index < "2023-04-01") | (s.index >= "2025-04-01")]
print("without the two 2023/24-2024/25 season windows:", fmt(stats(ex)))
