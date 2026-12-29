"""Remaining satellite ideas vs QQQ. Run from a data dir holding power.csv, ndvi.csv, ships.csv and the
price files <NAME>.csv (date,close) for UNG QQQ_W (weekly), JBSS SHV_AX AAC ELD MATX ZIM AUDUSD QQQ_M (monthly)."""
import pathlib
import numpy as np, pandas as pd

HERE = pathlib.Path(__file__).parent
COST = 0.002
load = lambda n: pd.read_csv(f"{n}.csv", index_col=0, parse_dates=True).iloc[:, 0]
month = lambda s: s.set_axis(s.index.to_period("M")).groupby(level=0).last()
last_full = pd.Period("2026-11", "M")

def stats(p, q, per):
    d = pd.concat([p, q], axis=1, sort=True).dropna(); p, q = d.iloc[:, 0], d.iloc[:, 1]
    beta = p.cov(q) / q.var(); e = p - beta * q; eq = (1 + p).cumprod()
    return dict(alpha=e.mean()*per, t=e.mean()/e.std()*np.sqrt(len(e)) if e.std() > 0 else 0.0, beta=beta,
                mdd=(eq/eq.cummax()-1).min(), n=len(p))
fmt = lambda s: f"alpha {s['alpha']:+6.1%}  t {s['t']:+5.2f}  beta {s['beta']:+.2f}  maxDD {s['mdd']:4.0%}  n {s['n']}"
net = lambda pos, r: pos * r - COST * pos.diff().abs().fillna(pos.abs())
def placebo(pos, r, min_shift):
    real = net(pos, r).mean(); v = pos.values
    alt = [(np.roll(v, k)*r.values - COST*np.abs(np.diff(np.roll(v, k), prepend=0))).mean() for k in range(min_shift, len(v)-min_shift)]
    return (1 + sum(a >= real for a in alt)) / (1 + len(alt))
def line(label, pos, r, q, per, min_shift):
    s = stats(net(pos, r), q, per); h = len(r)//2
    a1 = stats(net(pos, r).iloc[:h], q, per)["alpha"]; a2 = stats(net(pos, r).iloc[h:], q, per)["alpha"]
    print(f"  {label:44s}", fmt(s), f" halves {a1:+.0%}/{a2:+.0%}  placebo p {placebo(pos, r, min_shift):.2f}")
def rankcorr(x, y, seed=0):
    d = pd.concat([x, y], axis=1, sort=True).dropna(); a, b = d.iloc[:, 0].rank().values, d.iloc[:, 1].rank().values
    rho = np.corrcoef(a, b)[0, 1]; rng = np.random.default_rng(seed)
    p = np.mean([abs(np.corrcoef(a, rng.permutation(b))[0, 1]) >= abs(rho) for _ in range(5000)])
    return rho, p, len(d)

pw = pd.read_csv("power.csv", index_col=0, parse_dates=True)
nd = pd.read_csv("ndvi.csv", index_col=0, parse_dates=True)
cnt = pw.resample("MS").count()
mon = pw.resample("MS").mean()[cnt >= 25]; mon.index = mon.index.to_period("M")
nd.index = nd.index.to_period("M")
def pastz(s):
    """z-score against PAST values of the same calendar month"""
    out = pd.Series(np.nan, index=s.index)
    for m in range(1, 13):
        x = s[s.index.month == m]
        out[x.index] = (x - x.expanding(8).mean().shift()) / x.expanding(8).std().shift()
    return out

qm = month(load("QQQ_M"))[:last_full]; rq = qm.pct_change().dropna()
def monthly_returns(name, fx=None):
    p = month(load(name))[:last_full]
    if fx is not None: p = (p * fx.reindex(p.index)).dropna()   # local currency -> USD
    r = p.pct_change().dropna()
    return r.reindex(r.index.intersection(rq.index))
fx = month(load("AUDUSD"))
ret = {"JBSS": monthly_returns("JBSS"), "SHV_AX": monthly_returns("SHV_AX", fx), "ELD": monthly_returns("ELD", fx),
       "AAC": monthly_returns("AAC", fx), "MATX": monthly_returns("MATX"), "ZIM": monthly_returns("ZIM")}
print("=== buy & hold vs QQQ (monthly, USD)")
for n, r in ret.items(): print(f"  {n:8s}", fmt(stats(r, rq, 12)), f" from {r.index[0]}")

truth = lambda f: pd.read_csv(HERE/f, comment="#", index_col=0).iloc[:, 0]
# ---------------- almonds
print("\n=== ALMONDS: does bloom weather / satellite predict the crop?")
alm = truth("almonds.csv")
def window(s, y, months): 
    v = s.reindex([pd.Period(year=y, month=m, freq="M") for m in months]); return v.mean() if v.notna().all() else np.nan
def trend_anom(s, k=8):
    """log crop minus the trend fitted on the previous k years only"""
    out = {}
    for y in s.index:
        past = s[(s.index < y) & (s.index >= y - k)]
        if len(past) < 5: continue
        b, a = np.polyfit(past.index, np.log(past.values), 1); out[y] = np.log(s[y]) - (a + b*y)
    return pd.Series(out)
anom = trend_anom(alm); yoy = np.log(alm).diff().dropna()
R = "almond_ca|"
feats = {
    "bloom warmth (Feb-Mar T)":     lambda y: window(mon[R+"T2M"], y, [2, 3]),
    "bloom frost (Feb-Mar Tmin)":   lambda y: window(mon[R+"T2M_MIN"], y, [2, 3]),
    "bloom rain (Feb-Mar)":         lambda y: window(mon[R+"PRECTOTCORR"], y, [2, 3]),
    "winter soil moisture (Jan-Mar)": lambda y: window(mon[R+"GWETROOT"], y, [1, 2, 3]),
    "spring NDVI (Apr-Jun)":        lambda y: window(nd["almond_ca"], y, [4, 5, 6]),
    "summer heat (Jun-Jul Tmax)":   lambda y: window(mon[R+"T2M_MAX"], y, [6, 7]),
}
F = pd.DataFrame({k: {y: f(y) for y in alm.index} for k, f in feats.items()})
for k in F.columns:
    for label, target in (("vs trend", anom), ("vs last year", yoy)):
        rho, p, n = rankcorr(F[k], target)
        print(f"  {k:32s} {label:12s} rank corr {rho:+.2f}  p {p:.2f}  n {n}")
def walk_forward(F, target, first=8, lam=3.0):
    out = {}
    for y in target.index:
        tr = F.join(target.rename("t")).loc[lambda d: d.index < y].dropna()
        if len(tr) < first or F.loc[y].isna().any(): continue
        mu, sd = tr[F.columns].mean(), tr[F.columns].std()
        A = ((tr[F.columns]-mu)/sd).values; b = tr.t.values - tr.t.mean()
        w = np.linalg.solve(A.T@A + lam*np.eye(A.shape[1]), A.T@b)
        out[y] = tr.t.mean() + ((F.loc[y]-mu)/sd).values @ w
    return pd.Series(out)
early = F[["bloom warmth (Feb-Mar T)", "bloom frost (Feb-Mar Tmin)", "bloom rain (Feb-Mar)", "winter soil moisture (Jan-Mar)"]]
for label, target in (("trend anomaly", anom), ("yoy change", yoy)):
    pred = walk_forward(early, target); t = target.reindex(pred.index)
    print(f"  walk-forward bloom model, {label}: MAE {np.abs(pred-t).mean():.3f}  vs 'no change' {np.abs(t).mean():.3f}"
          f"  corr {np.corrcoef(pred, t)[0,1]:+.2f}  n {len(t)}")

print("\n  trading: SHV.AX = grower (long on short US crop), JBSS = nut processor (long on big crop)")
def yearly_pos(signal, r, start_month):
    pos = pd.Series(0.0, index=r.index)
    for y, v in signal.items():
        t0 = pd.Period(year=int(y), month=start_month, freq="M")
        pos[(pos.index >= t0) & (pos.index < t0 + 12)] = np.sign(v)
    return pos
bloom_sig = walk_forward(early, anom)
for name, side in (("SHV_AX", -1), ("JBSS", +1)):
    r = ret[name]; q = rq.reindex(r.index)
    line(f"{name} hindsight crop, buy in Feb (before bloom)", yearly_pos(side*anom, r, 2), r, q, 12, 12)
    line(f"{name} hindsight crop, buy in Aug (harvest)", yearly_pos(side*anom, r, 8), r, q, 12, 12)
    line(f"{name} bloom-weather model, buy in Apr", yearly_pos(side*bloom_sig, r, 4), r, q, 12, 12)

# ---------------- olives
print("\n=== OLIVES (Spain): does rain / soil moisture / heat predict the oil crop? (no liquid instrument)")
oil = truth("olive_oil.csv")          # season start year
O = "olive_spain|"
def span(s, y):  # months given as (year offset, month)
    def f(months):
        v = s.reindex([pd.Period(year=y+dy, month=m, freq="M") for dy, m in months]); return v.mean() if v.notna().all() else np.nan
    return f
wet = [(-1, m) for m in (10, 11, 12)] + [(0, m) for m in (1, 2, 3, 4, 5)]
OF = pd.DataFrame({
    "rain Oct-May":       {y: span(mon[O+"PRECTOTCORR"], y)(wet) for y in oil.index},
    "soil moisture Oct-May": {y: span(mon[O+"GWETROOT"], y)(wet) for y in oil.index},
    "flowering heat Apr-May": {y: span(mon[O+"T2M_MAX"], y)([(0, 4), (0, 5)]) for y in oil.index},
    "summer soil Jun-Sep": {y: span(mon[O+"GWETROOT"], y)([(0, m) for m in (6, 7, 8, 9)]) for y in oil.index},
    "NDVI Apr-Aug":       {y: span(nd["olive_spain"], y)([(0, m) for m in (4, 5, 6, 7, 8)]) for y in oil.index},
})
ochg = (np.log(oil) - np.log(oil).shift().rolling(4, min_periods=3).mean()).dropna()   # vs prior 4 seasons
for k in OF.columns:
    rho, p, n = rankcorr(OF[k], ochg); print(f"  {k:32s} rank corr {rho:+.2f}  p {p:.2f}  n {n}")
pred = walk_forward(OF[["rain Oct-May", "flowering heat Apr-May", "summer soil Jun-Sep"]], ochg)
t = ochg.reindex(pred.index)
print(f"  walk-forward model: MAE {np.abs(pred-t).mean():.3f} vs 'average crop' {np.abs(t).mean():.3f}  corr {np.corrcoef(pred, t)[0,1]:+.2f}"
      f"  right direction {np.mean(np.sign(pred)==np.sign(t)):.0%}  n {len(t)}")

june = walk_forward(OF[["rain Oct-May", "flowering heat Apr-May"]], ochg); tj = ochg.reindex(june.index)
print(f"  same model with data up to May only (4+ months before harvest): MAE {np.abs(june-tj).mean():.3f} vs {np.abs(tj).mean():.3f}"
      f"  corr {np.corrcoef(june, tj)[0,1]:+.2f}  right direction {np.mean(np.sign(june)==np.sign(tj)):.0%}")
alt = walk_forward(pd.DataFrame({"last season": ochg.reindex(oil.index).shift()}), ochg)
both = ochg.reindex(pred.index.intersection(alt.index))
print(f"  baseline 'alternate bearing' (last season only): MAE {np.abs(alt.reindex(both.index)-both).mean():.3f}  corr {np.corrcoef(alt.reindex(both.index), both)[0,1]:+.2f}  n {len(both)}")

# ---------------- cattle
print("\n=== AUSTRALIAN CATTLE: drought -> destocking?")
kill = truth("au_slaughter.csv"); C = "cattle_au|"
ann = lambda s: s.groupby(s.index.year).mean()
CF = pd.DataFrame({"soil moisture": ann(mon[C+"GWETROOT"]), "rain": ann(mon[C+"PRECTOTCORR"]), "NDVI": ann(nd["cattle_au"])})
for k in CF.columns:
    for label, f in (("slaughter change, same year", CF[k]), ("slaughter change, next year", CF[k].shift())):
        rho, p, n = rankcorr(f.diff(), np.log(kill).diff()); print(f"  {k:14s} change vs {label:28s} rank corr {rho:+.2f}  p {p:.2f}  n {n}")
print("  trading (signal known 2 weeks after month end, held next month)")
def weather_pos(z, r, side):
    s = (np.sign(z).where(z.abs() > 0.5, 0)*side).where(z.notna(), 0)
    s.index = s.index + 2   # month-end data + publication lag
    return s.reindex(r.index).fillna(0)
sig = {"soil moisture (wet = long)": pastz(mon[C+"GWETROOT"].rolling(3).mean()),
       "12m rain (wet = long)": pastz(mon[C+"PRECTOTCORR"].rolling(12).mean()),
       "NDVI (green = long)": pastz(nd["cattle_au"].reindex(mon.index).rolling(3, min_periods=2).mean())}
for name in ("ELD", "AAC"):
    r = ret[name]; q = rq.reindex(r.index)
    for k, z in sig.items(): line(f"{name} {k}", weather_pos(z, r, 1), r, q, 12, 12)
    good = np.log(CF["soil moisture"]).diff()
    hs = pd.Series({p: np.sign(good.get(p.year, np.nan)) for p in r.index}).fillna(0)
    line(f"{name} hindsight: know this year's soil moisture", hs, r, q, 12, 12)

# ---------------- ports
print("\n=== PORTS: ships counted on Sentinel-2")
sh = pd.read_csv("ships.csv", parse_dates=["date"])
M = sh.groupby(["area", sh.date.dt.to_period("M")]).ships.median().unstack(0)
q_true = truth("la_queue.csv"); q_true.index = pd.PeriodIndex(q_true.index, freq="M")
la = M["la_long_beach"].dropna()
rho, p, n = rankcorr(la, q_true); print(f"  LA/Long Beach satellite count vs reported queue: rank corr {rho:+.2f}  p {p:.3f}  n {n} months")
pre = q_true[q_true.index <= pd.Period("2021-10", "M")]
rho, p, n = rankcorr(la, pre); print(f"  same, before the queue moved offshore (to 2021-10): rank corr {rho:+.2f}  p {p:.3f}  n {n}")
print("  median count by year:", la.groupby(la.index.year).median().round(0).to_dict())
base = la[la.index.year == 2019]
z = (la - base.mean()) / base.std()
full = pd.period_range("2019-01", "2023-06", freq="M")
for name in ("MATX", "ZIM"):
    r = ret[name]; r = r[(r.index >= pd.Period("2019-02" if name == "MATX" else "2021-03", "M")) & (r.index <= pd.Period("2023-06", "M"))]
    qq = rq.reindex(r.index)
    s = (z > 1).astype(float); s.index = s.index + 1
    line(f"{name} long when satellite queue > normal", s.reindex(r.index).fillna(0), r, qq, 12, 3)
    s = (np.sign(z.diff(2))).fillna(0); s.index = s.index + 1
    line(f"{name} follow satellite 2-month change (long/short)", s.reindex(r.index).fillna(0), r, qq, 12, 3)
    s = np.sign(q_true.reindex(full).ffill().diff(2)).fillna(0); s.index = s.index - 1
    line(f"{name} hindsight: true queue change 1m early", s.reindex(r.index).fillna(0), r, qq, 12, 3)
for area in ("fujairah", "hormuz"):
    if area in M:
        x = M[area].dropna()
        print(f"  {area:9s} monthly median count:", {str(k): int(v) for k, v in x.items()})

# ---------------- solar & wind -> natural gas
print("\n=== WEATHER -> NATURAL GAS (UNG): upper bound with perfect weather forecasts, weekly")
def wk(s):
    return s.resample("W-FRI").last()
ung = wk(load("UNG")); qw = wk(load("QQQ_W"))
ru = ung.pct_change().dropna(); ru = ru[:"2026-11-27"]; qr = qw.pct_change().reindex(ru.index)
d = pw.resample("W-FRI").mean()
def seasonal_anom(s):
    """minus the mean of the same ISO week over the previous 10 years"""
    wkn = s.index.isocalendar().week.astype(int).values
    out = pd.Series(np.nan, index=s.index)
    for w in np.unique(wkn):
        x = s[wkn == w]; out[x.index] = x - x.rolling(10, min_periods=5).mean().shift()
    return out
temp = pw["cities_us|T2M"]
degree = ((18 - temp).clip(lower=0) + (temp - 18).clip(lower=0)).resample("W-FRI").mean()
demand = seasonal_anom(degree); wind = seasonal_anom(d["wind_us|WS50M"])
zz = lambda s: s / s.rolling(520, min_periods=100).std().shift()
need = zz(demand) - zz(wind)     # more heating/cooling, less wind -> more gas burned
print("  buy&hold UNG", fmt(stats(ru, qr, 52)))
line("always short UNG (control)", pd.Series(-1.0, index=ru.index), ru, qr, 52, 52)
for label, comp in (("demand + wind", need), ("demand only", zz(demand)), ("wind only", -zz(wind))):
    for k, when in ((2, "weather 2 weeks after the held week"), (1, "weather 1 week after"), (0, "weather of the held week"), (-1, "weather of the week before")):
        sig_ = comp.shift(-k)                     # value for week t+k placed on week t
        pos = (np.sign(sig_).where(sig_.abs() > 0.5, 0)).reindex(ru.index).fillna(0)
        line(f"{label}, {when}", pos, ru, qr, 52, 52)

print("\n=== same with REAL forecasts: GEFS issued Friday, position held the following week")
g = pd.read_csv("gefs.csv", index_col=0, parse_dates=True)
clim = degree - demand                                             # normal degree days of that week
def forecast_anom(col, ahead):
    """value on the issue Friday; bias = mean error over the last 52 forecasts already verified"""
    target = g.index + pd.Timedelta(weeks=ahead)
    raw = pd.Series(g[col].values - clim.reindex(target).values, index=g.index)
    err = pd.Series(g[col].values - degree.reindex(target).values, index=g.index)
    return raw - err.shift(ahead).rolling(52, min_periods=8).mean(), pd.Series(demand.reindex(target).values, index=g.index)
a1, act1 = forecast_anom("wk1", 1); a2, act2 = forecast_anom("wk2", 2)
print(f"  forecast skill (corr with what happened): days 1-7 {a1.corr(act1):+.2f}, days 8-14 {a2.corr(act2):+.2f}")
revision = a1 - a2.reindex(g.index - pd.Timedelta(weeks=1)).set_axis(g.index)   # same target week, one week later
weeks = (g.index + pd.Timedelta(weeks=1)).intersection(ru.index)
r_, q_ = ru.reindex(weeks), qr.reindex(weeks)
def held(sig):
    z = sig / sig.expanding(26).std().shift()
    z.index = z.index + pd.Timedelta(weeks=1)
    return (np.sign(z).where(z.abs() > 0.5, 0)).reindex(weeks).fillna(0)
for label, sig_ in (("days 1-7 forecast", a1), ("days 8-14 forecast", a2), ("revision vs last week's forecast", revision)):
    line(label, held(sig_), r_, q_, 52, 52)
for k, label in ((1, "perfect forecast, days 8-14, same weeks"), (0, "perfect forecast, days 1-7, same weeks")):
    c = zz(demand).shift(-k)
    line(label, np.sign(c).where(c.abs() > 0.5, 0).reindex(weeks).fillna(0), r_, q_, 52, 52)
