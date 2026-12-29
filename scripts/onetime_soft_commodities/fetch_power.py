"""NASA POWER (MERRA-2) daily rain, root-zone soil moisture, max temperature per region -> power.csv."""
import json, requests, numpy as np, pandas as pd, numcodecs
from concurrent.futures import ThreadPoolExecutor
import regions
REGIONS = regions.REGIONS
VARS = getattr(regions, "VARS", ("PRECTOTCORR", "GWETROOT", "T2M_MAX"))
B = "https://nasa-power.s3.amazonaws.com/merra2/temporal/power_merra2_daily_temporal_utc.zarr"
meta = requests.get(f"{B}/.zmetadata", timeout=120).json()["metadata"]
def chunk(var, key):
    a = meta[f"{var}/.zarray"]
    r = requests.get(f"{B}/{var}/{key}", timeout=120)
    if r.status_code == 404: return np.full(a["chunks"], np.nan)  # unwritten (future) chunk
    r.raise_for_status()
    raw = numcodecs.get_codec(a["compressor"]).decode(r.content)
    for f in reversed(a.get("filters") or []): raw = numcodecs.get_codec(f).decode(raw)
    return np.frombuffer(raw, dtype=a["dtype"]).reshape(a["chunks"], order=a["order"])
def coord(var):
    a = meta[f"{var}/.zarray"]
    n = -(-a["shape"][0] // a["chunks"][0])
    return np.concatenate([chunk(var, str(i)) for i in range(n)])[:a["shape"][0]]
lat, lon, t = coord("lat"), coord("lon"), coord("time")
dates = pd.Timestamp("1980-12-31") + pd.to_timedelta(t, unit="D")
def series(var, la, lo):
    y, x = int(np.abs(lat - la).argmin()), int(np.abs(lon - lo).argmin())
    nt, ct, cy, cx = meta[f"{var}/.zarray"]["shape"][0], *meta[f"{var}/.zarray"]["chunks"]
    v = np.concatenate([chunk(var, f"{i}.{y//cy}.{x//cx}")[:, y % cy, x % cx] for i in range(-(-nt // ct))])[:nt].astype(float)
    at = meta[f"{var}/.zattrs"]
    for k in ("_FillValue", "missing_value"):
        if k in at: v[v == float(at[k])] = np.nan
    v[(v < -900)] = np.nan
    return v * at.get("scale_factor", 1) + at.get("add_offset", 0)
def one(job):
    m, var = job
    return m, var, np.nanmean([series(var, la, lo) for la, lo in REGIONS[m]], axis=0)
jobs = [(m, v) for m in REGIONS for v in VARS]
with ThreadPoolExecutor(9) as ex:
    out = {f"{m}|{v}": s for m, v, s in ex.map(one, jobs)}
df = pd.DataFrame(out, index=dates)[: "2026-12-28"].dropna(how="all")
df.to_csv("power.csv")
print(df.index[0].date(), df.index[-1].date(), len(df)); print(df.groupby(df.index.year).mean().loc[[1990, 2015, 2023, 2025]].T.round(2).to_string())
