"""Score six detection methods against the documented outages (needs *.npz and no2.json)."""
import json, numpy as np, pandas as pd
from common import *
no2 = json.load(open("no2.json"))
def metrics(name):
    z = np.load(f"{name}.npz")
    d = z["data"].astype(np.float32) / 1e4; scl = z["scl"]; idx = pd.to_datetime(z["dates"])
    b12, b11, b8a, b04 = d[:, 0], d[:, 1], d[:, 2], d[:, 3]
    clear = ~np.isin(scl, [0, 3, 8, 9, 10])
    loose = (b12 > .15) & (b12 > 1.05*b11) & (b12 > 1.2*b8a)
    strict = (b12 > .5) & (b12 > 1.3*b11) & (b12 > 1.5*b8a)
    ex = b12 - np.median(b12, axis=0)                     # remove always-bright roofs
    anom = (ex > .3) & (b12 > 1.1*b11) & (b12 > 1.2*b8a)
    cloudfree = (~clear).mean((1, 2)) < .05
    plume = ((b04 - np.median(b04, axis=0)) > .2) & (b11 < b04*1.2)
    out = {
      "S2 loose threshold": loose.sum((1, 2)),
      "S2 strict threshold": strict.sum((1, 2)),
      "S2 static-removed": anom.sum((1, 2)),
      "S2 excess intensity": np.where(anom, ex, 0).sum((1, 2)),
    }
    out = {k: pd.Series(np.log1p(v.astype(float)), index=idx) for k, v in out.items()}
    out["S2 steam plume"] = pd.Series(np.log1p(plume.sum((1, 2)).astype(float)), index=idx)[cloudfree]
    if name in no2:
        out["S5P NO2"] = pd.Series({pd.Timestamp(a): b for a, b in no2[name]}).sort_index()
    return out
def score(s, start, end):
    start, end = pd.Timestamp(start), pd.Timestamp(end or "2026-12-31")
    inw = (s.index >= start) & (s.index <= end)
    a, b = s[inw].values, s[~inw].values
    if len(a) < 3 or len(b) < 10: return None
    auc = ((b[:, None] > a[None]).mean() + .5*(b[:, None] == a[None]).mean())
    # placebo: same-length windows elsewhere in the record; how often is the drop as big?
    real = b.mean() - a.mean(); L = end - start; drops = []
    for t in pd.date_range(s.index[0], s.index[-1] - min(L, pd.Timedelta(days=365)), freq="7D"):
        w = (s.index >= t) & (s.index <= t + L)
        if w.sum() >= 3 and (~w).sum() >= 10 and not (t <= end and t + L >= start):
            drops.append(s[~w].mean() - s[w].mean())
    p = (np.sum(np.array(drops) >= real) + 1) / (len(drops) + 1) if len(drops) >= 10 else np.nan
    return auc, p, len(a), a.mean(), b.mean()
M = {n: metrics(n) for n in SITES}
rows = []
for name, ev in EVENTS.items():
    for alg, s in M[name].items():
        r = score(s, *ev)
        if r: rows.append((name, alg, *r))
t = pd.DataFrame(rows, columns=["site", "method", "auc", "p", "n_out", "during", "normal"])
pd.set_option("display.width", 200)
print(t.pivot(index="method", columns="site", values="auc").round(2).to_string())
print("\nplacebo p"); print(t.pivot(index="method", columns="site", values="p").round(2).to_string())
print("\nimages during outage"); print(t.pivot(index="method", columns="site", values="n_out").to_string())
print("\nmean AUC / hits (auc>=.7 & p<=.05)")
print(t.assign(hit=(t.auc >= .7) & (t.p <= .05)).groupby("method").agg(auc=("auc", "mean"), hits=("hit", "sum"), tests=("hit", "size")).round(2))
# negative controls: the same event windows applied to sites with no plant
for c in ("CityCtrl", "FarmCtrl"):
    for alg, s in M[c].items():
        r = score(s, "2025-06-01", "2025-09-30")
        if r and (r[0] >= .7 or r[1] <= .05): print("control false alarm", c, alg, round(r[0], 2), round(r[1], 2))

print("\n=== NO2 seasonal check (mean excess x1e6, n)")
def m(name, a, b):
    s = M[name]["S5P NO2"][a:b]; return f"{s.mean()*1e6:6.1f} (n={len(s)})"
for n in ("Mesaieed", "RasLaffan"):
    print(n, "outage 2026", m(n, "2026-03-04", "2026-04-15"), "| same weeks 2025", m(n, "2025-03-04", "2025-04-15"))
print("AbuQir outage", m("AbuQir","2025-06-13","2025-06-29"), "| 30d before", m("AbuQir","2025-05-14","2025-06-12"), "| 30d after", m("AbuQir","2025-06-30","2025-07-30"))
print("Yazoo outage (Nov25-Oct26)", m("Yazoo","2025-11-05","2026-10-31"), "| year before", m("Yazoo","2024-11-05","2025-10-31"))
print("PointLisas outage (Nov-Dec 25)", m("PointLisas","2025-10-23","2025-12-31"), "| same 2026", m("PointLisas","2026-10-23","2026-12-31"),"| Jan-Oct 25", m("PointLisas","2025-01-01","2025-10-22"))
for n in ("Pulawy","Jonava"):
    a,b = EVENTS[n]; print(n, "outage", m(n,a,b), "| same weeks 2021", m(n,a.replace("2022","2021"),b.replace("2022","2021")))
