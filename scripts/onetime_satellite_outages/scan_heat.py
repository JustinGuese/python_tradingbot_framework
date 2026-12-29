"""First-pass Sentinel-2 flame scan, 2025, 12 plant sites + 3 controls (strict rule) -> res2.json."""
import json, re, sys, requests, numpy as np, rasterio, mgrs
from concurrent.futures import ThreadPoolExecutor
from rasterio.warp import transform
from rasterio.windows import from_bounds
from PIL import Image
B = "https://sentinel-cogs.s3.us-west-2.amazonaws.com"
# approximate coordinates; checked against true-colour chips
PLANTS = {
 "Donaldsonville_US": (30.085, -90.955), "PortNeal_US": (42.33, -96.37),
 "Verdigris_US": (36.23, -95.73), "Enid_US": (36.38, -97.77),
 "Geismar_US": (30.23, -91.05), "Redwater_CA": (53.84, -113.09),
 "Piesteritz_DE": (51.875, 12.585), "Pulawy_PL": (51.465, 21.965),
 "Jonava_LT": (55.08, 24.34), "PointLisas_TT": (10.40, -61.48),
 "Mesaieed_QA": (24.91, 51.57), "AbuQir_EG": (31.27, 30.09), "CTRL_flare_RasLaffan": (25.90, 51.55), "CTRL_farm": (42.45, -96.20), "CTRL_city": (52.52, 13.40),
}
HALF = 1500  # metres
S = requests.Session()

def scenes(lat, lon):
    t = mgrs.MGRS().toMGRS(lat, lon, MGRSPrecision=0)
    out = {}
    for m in range(1, 13):
        p = f"sentinel-s2-l2a-cogs/{int(t[:2])}/{t[2]}/{t[3:5]}/2025/{m}/"
        x = S.get(f"{B}/?list-type=2&prefix={p}&delimiter=/", timeout=60).text
        for k in re.findall(r"<Prefix>([^<]+_L2A/)</Prefix>", x):
            n = k.rstrip("/").split("/")[-1]
            out[n.split("_")[2]] = k  # one scene per date
    return sorted(out.items())

def window(url, lat, lon):
    with rasterio.open(url) as d:
        x, y = transform("EPSG:4326", d.crs, [lon], [lat])
        w = from_bounds(x[0]-HALF, y[0]-HALF, x[0]+HALF, y[0]+HALF, d.transform).round_offsets().round_lengths()
        return d.read(window=w, boundless=True)

def one(name, date, key):
    lat, lon = PLANTS[name]
    try:
        n = key.rstrip("/").split("/")[-1]
        props = S.get(f"{B}/{key}{n}.json", timeout=60).json()["properties"]
        scl = window(f"{B}/{key}SCL.tif", lat, lon)[0]
        if (scl == 0).mean() > 0.05: return None
        cloud = float(np.isin(scl, [3, 8, 9, 10]).mean())
        if cloud > 0.3: return (date, cloud, None, None)
        off = 0 if props.get("earthsearch:boa_offset_applied") or props.get("s2:processing_baseline", "0") < "04" else 0.1
        b12, b11, b8a = (window(f"{B}/{key}{b}.tif", lat, lon)[0].astype(float)*1e-4 - off for b in ("B12", "B11", "B8A"))
        # strict flame pixel: SWIR2 very bright and well above SWIR1 and NIR
        hot = (b12 > 0.5) & (b12 > 1.3*b11) & (b12 > 1.5*b8a)
        return (date, cloud, int(hot.sum()), float(b12[hot].max()) if hot.any() else 0.0)
    except Exception as e:
        return ("ERR", date, str(e)[:100], None)

res = {}
with ThreadPoolExecutor(24) as ex:
    for name, (lat, lon) in PLANTS.items():
        sc = scenes(lat, lon)
        r = [x for x in ex.map(lambda s: one(name, *s), sc) if x]
        errs = [x for x in r if x[0] == "ERR"]
        ok = [x for x in r if x[0] != "ERR"]
        clear = [x for x in ok if x[2] is not None]
        hot = [x for x in clear if x[2] > 0]
        res[name] = ok
        print(f"{name:20s} scenes={len(sc)} clear={len(clear)} hot={len(hot)} "
              f"rate={len(hot)/max(len(clear),1):.0%} med_px={np.median([x[2] for x in hot]) if hot else 0} errs={len(errs)} {errs[:1]}", flush=True)
        
json.dump(res, open("res2.json", "w"))
