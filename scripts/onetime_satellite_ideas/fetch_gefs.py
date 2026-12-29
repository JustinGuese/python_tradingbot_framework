"""Historic NOAA GEFS 2 m temperature forecasts, issued Friday 00 UTC, for four US cities -> gefs.csv.
2012-2019: v12 reforecast (control member). 2020-10 on: operational ensemble mean. Days 1-14, 06+18 UTC."""
import os, sys, requests, numpy as np, pandas as pd, eccodes
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from regions import REGIONS
CITIES = REGIONS["cities_us"]
STEPS = [24*d + h for d in range(1, 15) for h in (6, 18)]      # d=1 is the Saturday after issue
RE = "https://noaa-gefs-retrospective.s3.amazonaws.com/GEFSv12/reforecast"
OP = "https://noaa-gefs-pds.s3.amazonaws.com"
S = requests.Session()

def get(url, **kw):
    for i in range(4):
        try:
            r = S.get(url, timeout=90, **kw); r.raise_for_status(); return r
        except Exception:
            if i == 3: raise

def index(url):
    rows = [l.split(":") for l in get(url + ".idx").text.strip().split("\n")]
    out = {}
    for i, r in enumerate(rows):
        if r[3] == "TMP" and r[4] == "2 m above ground":
            end = int(rows[i+1][1]) - 1 if i + 1 < len(rows) else ""
            out[int(r[5].split()[0])] = f"bytes={r[1]}-{end}"
    return out

def decode(raw):
    g = eccodes.codes_new_from_message(raw)
    try:
        ni, nj = eccodes.codes_get(g, "Ni"), eccodes.codes_get(g, "Nj")
        la0 = eccodes.codes_get(g, "latitudeOfFirstGridPointInDegrees")
        di = eccodes.codes_get(g, "iDirectionIncrementInDegrees")
        dj = eccodes.codes_get(g, "jDirectionIncrementInDegrees")
        v = eccodes.codes_get_values(g).reshape(nj, ni)
        return float(np.mean([v[round((la0 - la) / dj), round((lo % 360) / di)] for la, lo in CITIES])) - 273.15
    finally:
        eccodes.codes_release(g)

def urls(day):
    """step -> (file url, range header)"""
    d = day.strftime("%Y%m%d")
    out = {}
    if day.year <= 2019:
        long = "10-35" if day.day_of_week == 2 else "10-16"      # Wednesday runs go to 35 days
        files = [f"{RE}/{day.year}/{d}00/c00/Days:{p}/tmp_2m_{d}00_c00.grib2" for p in ("1-10", long)]
        for f in files:
            for h, rng in index(f).items():
                if h in STEPS: out.setdefault(h, (f, rng))
    else:
        def one(h):
            f = f"{OP}/gefs.{d}/00/atmos/pgrb2ap5/geavg.t00z.pgrb2a.0p50.f{h:03d}"
            return h, (f, index(f)[h])
        with ThreadPoolExecutor(8) as ex: out = dict(ex.map(one, STEPS))
    return out

def week(day):
    try:
        u = urls(day)
        def one(h):
            f, rng = u[h]
            return decode(get(f, headers={"Range": rng}).content)
        with ThreadPoolExecutor(8) as ex: t = list(ex.map(one, STEPS))
        daily = np.array(t).reshape(14, 2).mean(axis=1)
        dd = np.abs(daily - 18)                    # heating + cooling degrees
        return dict(date=day.strftime("%Y-%m-%d"), wk1=float(dd[:7].mean()), wk2=float(dd[7:].mean()))
    except Exception as e:
        return dict(date=day.strftime("%Y-%m-%d"), error=f"{type(e).__name__} {str(e)[:80]}")

if __name__ == "__main__":
    fridays = list(pd.date_range("2012-01-06", "2019-12-27", freq="W-FRI")) + list(pd.date_range("2020-10-02", "2026-11-27", freq="W-FRI"))
    have = pd.read_csv("gefs.csv").to_dict("records") if os.path.exists("gefs.csv") else []
    done = {r["date"] for r in have}
    todo = [d for d in fridays if d.strftime("%Y-%m-%d") not in done]
    rows, bad = list(have), []
    print("weeks", len(todo), flush=True)
    with ProcessPoolExecutor(8) as ex:
        for i, r in enumerate(ex.map(week, todo), 1):
            (bad if "error" in r else rows).append(r)
            if i % 25 == 0 or i == len(todo):
                pd.DataFrame(rows).sort_values("date").to_csv("gefs.csv", index=False); print(i, "bad", len(bad), bad[-1:] , flush=True)
    print("GEFS DONE", len(rows), "failed", len(bad))
