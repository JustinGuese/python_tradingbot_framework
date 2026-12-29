"""Sentinel-2 B12/B11/B8A/B04 + SCL chips (3x3 km) per site -> <site>.npz."""
import re, requests, numpy as np, rasterio, mgrs, os
from concurrent.futures import ThreadPoolExecutor
from rasterio.warp import transform
from rasterio.windows import from_bounds
from common import *
B = "https://sentinel-cogs.s3.us-west-2.amazonaws.com"
def get(u):
    for i in range(3):
        try: return requests.get(u, timeout=60)
        except Exception: 
            if i == 2: raise
def window(url, lat, lon, res):
    with rasterio.open(url) as d:
        x, y = transform("EPSG:4326", d.crs, [lon], [lat])
        w = from_bounds(x[0]-1500, y[0]-1500, x[0]+1500, y[0]+1500, d.transform).round_offsets().round_lengths()
        return d.read(1, window=w, boundless=True, out_shape=(150, 150))
def one(args):
    lat, lon, key = args
    try:
        n = key.rstrip("/").split("/")[-1]
        scl = window(f"{B}/{key}SCL.tif", lat, lon, 20)
        if (scl == 0).mean() > 0.05: return None
        cloud = float(np.isin(scl, [3, 8, 9, 10]).mean())
        if cloud > 0.3: return None
        p = get(f"{B}/{key}{n}.json").json()["properties"]
        off = 0 if p.get("earthsearch:boa_offset_applied") or str(p.get("s2:processing_baseline", "0")) < "04" else 1000
        bands = [np.clip(window(f"{B}/{key}{b}.tif", lat, lon, 20).astype(np.int32) - off, 0, 65535).astype(np.uint16)
                 for b in ("B12", "B11", "B8A", "B04")]
        return n.split("_")[2], np.stack(bands), scl
    except Exception as e:
        return ("ERR", str(e)[:120], None)
def main():
    for name, (lat, lon, a, b) in SITES.items():
        if os.path.exists(f"{name}.npz"): continue
        t = mgrs.MGRS().toMGRS(lat, lon, MGRSPrecision=0)
        keys = {}
        for y, m in months(a, b):
            x = get(f"{B}/?list-type=2&prefix=sentinel-s2-l2a-cogs/{int(t[:2])}/{t[2]}/{t[3:5]}/{y}/{m}/&delimiter=/").text
            for k in re.findall(r"<Prefix>([^<]+_L2A/)</Prefix>", x):
                keys[k.rstrip("/").split("/")[-1].split("_")[2]] = k
        with ThreadPoolExecutor(24) as ex:
            r = [v for v in ex.map(one, [(lat, lon, keys[d]) for d in sorted(keys)]) if v]
        errs = [v for v in r if v[0] == "ERR"]; r = [v for v in r if v[0] != "ERR"]
        np.savez_compressed(f"{name}.npz", dates=[v[0] for v in r], data=np.stack([v[1] for v in r]), scl=np.stack([v[2] for v in r]))
        print(name, "listed", len(keys), "usable", len(r), "errors", len(errs), errs[:1], flush=True)
    print("S2 DONE")


if __name__ == "__main__":
    main()
