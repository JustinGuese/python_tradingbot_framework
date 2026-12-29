"""Sentinel-5P NO2 core-minus-ring excess per site and day -> no2.json."""
import re, requests, numpy as np, rasterio, json, datetime as dt
from concurrent.futures import ThreadPoolExecutor
from rasterio.windows import from_bounds
from common import *
B = "https://meeo-s5p.s3.amazonaws.com"
def get(u):
    for i in range(3):
        try: return requests.get(u, timeout=60)
        except Exception:
            if i == 2: raise
LIST = {}
def listing(day):
    if day not in LIST:
        x = get(f"{B}/?list-type=2&prefix=COGT/OFFL/L2__NO2___/{day:%Y/%m/%d}/").text
        LIST[day] = re.findall(r"<Key>([^<]+_PRODUCT_nitrogendioxide_tropospheric_column_4326\.tif)</Key>", x)
    return LIST[day]
def one(args):
    name, lat, lon, day = args
    t = dt.datetime.combine(day, dt.time()) + dt.timedelta(hours=13.5 - lon / 15)
    for k in listing(day):
        s, e = [dt.datetime.strptime(v, "%Y%m%dT%H%M%S") for v in re.search(r"NO2____(\d{8}T\d{6})_(\d{8}T\d{6})", k).groups()]
        if not s <= t <= e: continue
        try:
            def read(u, r):
                with rasterio.open(u) as d:
                    return d.read(1, window=from_bounds(lon-r, lat-r, lon+r, lat+r, d.transform), boundless=True, fill_value=np.nan, masked=False).astype(float), d.nodata
            a, nd = read(f"{B}/{k}", 0.6)
            q, qnd = read(f"{B}/{k.replace('nitrogendioxide_tropospheric_column', 'qa_value')}", 0.6)
            if nd is not None: a[a == nd] = np.nan
            a[np.abs(a) > 1] = np.nan
            qmax = np.nanmax(q) if np.isfinite(q).any() else 0
            a[~(q >= (0.75 if qmax <= 1.5 else 75))] = np.nan
            h, w = a.shape
            yy, xx = np.mgrid[0:h, 0:w]
            r = np.hypot((yy + .5) / h * 1.2 - .6, (xx + .5) / w * 1.2 - .6)
            core, ring = a[r < 0.12], a[(r > 0.3) & (r < 0.6)]
            if np.isfinite(core).mean() < 0.5 or np.isfinite(ring).mean() < 0.3: continue
            return name, str(day), float(np.nanmean(core) - np.nanmedian(ring))
        except Exception:
            continue
    return None
jobs = []
for name, (lat, lon, a, b) in SITES.items():
    y, m = map(int, a.split("-")); d = dt.date(y, m, 1)
    while f"{d:%Y-%m}" <= b and d < dt.date(2026, 12, 29):
        jobs.append((name, lat, lon, d)); d += dt.timedelta(1)
print(len(jobs), "site-days", flush=True)
out = {}
with ThreadPoolExecutor(32) as ex:
    for i, r in enumerate(ex.map(one, jobs)):
        if r: out.setdefault(r[0], []).append(r[1:])
        if i % 500 == 499:
            json.dump(out, open("no2.json", "w")); print(i + 1, {k: len(v) for k, v in out.items()}, flush=True)
json.dump(out, open("no2.json", "w"))
print("NO2 DONE", {k: len(v) for k, v in out.items()})
