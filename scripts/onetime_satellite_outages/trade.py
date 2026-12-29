"""Event trades around outage news vs QQQ. Usage: trade.py prices.csv (date,CF,NTR,QQQ daily closes)."""
import sys, numpy as np, pandas as pd
px = pd.read_csv(sys.argv[1], index_col=0, parse_dates=True)[["CF", "NTR", "QQQ"]].dropna()
r = px.pct_change().dropna()
def stats(p, q):
    beta = p.cov(q) / q.var(); e = p - beta * q
    eq = (1 + p).cumprod()
    return f"alpha {e.mean()*252:+.1%}/yr  t {e.mean()/e.std()*np.sqrt(len(e)):+.2f}  beta {beta:.2f}  corr {p.corr(q):.2f}  maxDD {(eq/eq.cummax()-1).min():.0%}"
print(px.index[0].date(), "->", px.index[-1].date())
print("QQQ total", f"{px.QQQ.iloc[-1]/px.QQQ.iloc[0]-1:+.0%}")
for s in ("CF", "NTR"): print("hold", s.ljust(4), stats(r[s], r.QQQ), f"total {px[s].iloc[-1]/px[s].iloc[0]-1:+.0%}")
# news date, direction per stock: +1 rival outage (long), -1 own plant (short), 0 not traded
EV = [("EU gas cuts (Azoty)", "2022-08-23", 1, 1), ("Lithuania Achema", "2022-09-01", 1, 1),
      ("Egypt gas halt", "2025-06-13", 1, 1), ("Nutrien Trinidad", "2025-10-23", 0, -1),
      ("CF Yazoo City fire", "2025-11-05", -1, 0), ("Qatar halt", "2026-03-02", 1, 1)]
beta = {s: r[s].cov(r.QQQ) / r.QQQ.var() for s in ("CF", "NTR")}
for lead in (5, 1, 0):
    pos = pd.DataFrame(0.0, index=r.index, columns=["CF", "NTR"]); cars = []
    for name, d, a, b in EV:
        i = r.index.searchsorted(pd.Timestamp(d))
        # return on day j is close(j-1)->close(j)
        sl = slice(i - lead + 1, i + 11)
        w = np.array([a, b], float); w /= np.abs(w).sum()
        pos.iloc[sl] = w
        ar = sum(w[k] * (r[s].iloc[sl] - beta[s] * r.QQQ.iloc[sl]) for k, s in enumerate(["CF", "NTR"]))
        cars.append((name, ar.sum()))
    c = np.array([x for _, x in cars])
    strat = (pos * r[["CF", "NTR"]]).sum(axis=1)
    cost = pos.diff().abs().sum(axis=1).fillna(0) * 0.0005
    print(f"\n== enter {lead} trading days before news (0 = at news-day close), exit +10")
    print("  per-event abnormal return:", ", ".join(f"{n} {v:+.1%}" for n, v in cars))
    print(f"  mean {c.mean():+.1%}  event t {c.mean()/c.std(ddof=1)*np.sqrt(len(c)):+.2f}  hit {int((c>0).sum())}/{len(c)}")
    net = strat - cost
    years = len(net) / 252
    print("  strategy over 5y:", stats(net, r.QQQ), f"| raw return {(1 + net).prod() ** (1 / years) - 1:+.1%}/yr, in market {(pos.abs().sum(axis=1) > 0).mean():.0%} of days")
