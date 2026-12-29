"""Count large vessels on free Sentinel-2 10 m near-infrared images. Run from a data dir -> ships.csv."""
import os, re, requests, numpy as np, pandas as pd, rasterio, mgrs
from concurrent.futures import ThreadPoolExecutor
from rasterio.warp import transform_bounds
from rasterio.windows import from_bounds
from scipy import ndimage

B = "https://sentinel-cogs.s3.us-west-2.amazonaws.com"
AREAS = {  # name: (west, south, east, north, first month, last month)
    "la_long_beach": (-118.27, 33.60, -118.02, 33.75, "2019-01", "2022-12"),
    "fujairah":      (56.38, 25.12, 56.55, 25.35, "2025-07", "2026-12"),
    "hormuz":        (56.25, 26.30, 56.65, 26.65, "2025-07", "2026-12"),
}
MIN_PX, MAX_PX, RISE = 20, 800, 500   # 20 px = 0.2 ha; RISE = reflectance x1e4 above open water
MIN_ELONGATION = 2.5                  # hulls are long and thin; glint and whitecap blobs mostly are not

def get(u):
    for i in range(3):
        try:
            return requests.get(u, timeout=60)
        except Exception:
            if i == 2: raise

def months(a, b):
    return [(p.year, p.month) for p in pd.period_range(a, b, freq="M")]

def read(url, box, res):
    with rasterio.open(url) as d:
        w = from_bounds(*transform_bounds("EPSG:4326", d.crs, *box), d.transform).round_offsets().round_lengths()
        return d.read(1, window=w, boundless=True, fill_value=0)

def load(keys, box):
    """one day: mosaic of the tiles that touch the box (nodata is 0)"""
    try:
        scl = np.max([read(f"{B}/{k}SCL.tif", box, 20) for k in keys], axis=0)
        if (scl == 0).mean() > 0.02 or np.isin(scl, [8, 9, 10]).mean() > 0.05: return None
        n = keys[0].rstrip("/").split("/")[-1]
        p = get(f"{B}/{keys[0]}{n}.json").json()["properties"]
        off = 0 if p.get("earthsearch:boa_offset_applied") or str(p.get("s2:processing_baseline", "0")) < "04" else 1000
        nir = np.max([read(f"{B}/{k}B08.tif", box, 10) for k in keys], axis=0)
        return n.split("_")[2], np.clip(nir.astype(np.int32) - off, 0, 65535).astype(np.uint16)
    except Exception as e:
        print("ERR", keys[0], str(e)[:100], flush=True)

rows = pd.read_csv("ships.csv").to_dict("records") if os.path.exists("ships.csv") else []
done = {r["area"] for r in rows}
for name, (w, s, e, n, a, b) in AREAS.items():
    if name in done: continue
    box = (w, s, e, n)
    tiles = sorted({mgrs.MGRS().toMGRS(la, lo, MGRSPrecision=0) for la in (s, n) for lo in (w, e)})
    keys = {}
    for t in tiles:
        for y, m in months(a, b):
            x = get(f"{B}/?list-type=2&prefix=sentinel-s2-l2a-cogs/{int(t[:2])}/{t[2]}/{t[3:5]}/{y}/{m}/&delimiter=/").text
            day = {k.rstrip("/").split("/")[-1].split("_")[2]: k for k in re.findall(r"<Prefix>([^<]+_L2A/)</Prefix>", x)}
            for d, k in day.items(): keys.setdefault(d, []).append(k)
    days = sorted(keys)
    with ThreadPoolExecutor(8) as ex:
        # land mask: pixels bright in the median of 15 spread-out clear scenes (ships move, land does not)
        sample = [v for v in ex.map(lambda d: load(keys[d], box), days[:: max(len(days) // 40, 1)]) if v][:15]
        land = ndimage.binary_dilation(np.median(np.stack([v[1] for v in sample]), axis=0) > 600, iterations=5)
        def count(d):
            v = load(keys[d], box)
            if not v: return None
            nir = v[1]; water = nir[~land]
            lab, k = ndimage.label((nir > np.median(water) + RISE) & ~land, structure=np.ones((3, 3)))
            size = np.bincount(lab.ravel())[1:]
            ships = 0
            for i, sl in enumerate(ndimage.find_objects(lab), 1):
                if not MIN_PX <= size[i-1] <= MAX_PX: continue
                ev = np.linalg.eigvalsh(np.cov(np.array(np.nonzero(lab[sl] == i))) + np.eye(2) / 12)
                ships += bool(np.sqrt(ev[1] / ev[0]) >= MIN_ELONGATION)
            return dict(area=name, date=v[0], ships=int(ships), any_shape=int(((size >= MIN_PX) & (size <= MAX_PX)).sum()),
                        big_blobs=int((size > MAX_PX).sum()))
        got = [r for r in ex.map(count, days) if r]
    rows += got
    print(name, tiles, "listed", len(days), "usable", len(got), "land share", round(float(land.mean()), 2), flush=True)
    pd.DataFrame(rows).to_csv("ships.csv", index=False)
print("SHIPS DONE")
