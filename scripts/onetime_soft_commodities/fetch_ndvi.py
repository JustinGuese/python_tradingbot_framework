"""NOAA CDR daily NDVI (AVHRR/VIIRS satellite), 4 days a month, max composite per region -> ndvi.csv."""
import io, re, requests, numpy as np, pandas as pd, h5py
from concurrent.futures import ProcessPoolExecutor
from regions import REGIONS
B = "https://noaa-cdr-ndvi-pds.s3.amazonaws.com"
DAYS = {"01", "08", "15", "22"}
class Remote(io.RawIOBase):
    """Seekable HTTP file with a small block cache, so h5py only pulls what it reads."""
    N = 1 << 17
    def __init__(self, url, size):
        self.url, self.size, self.pos, self.c, self.s = url, size, 0, {}, requests.Session()
    def seekable(self): return True
    def readable(self): return True
    def tell(self): return self.pos
    def seek(self, o, w=0):
        self.pos = o if w == 0 else self.pos + o if w == 1 else self.size + o
        return self.pos
    def block(self, i):
        if i not in self.c:
            for k in range(3):
                try:
                    r = self.s.get(self.url, headers={"Range": f"bytes={i*self.N}-{min((i+1)*self.N, self.size)-1}"}, timeout=60)
                    r.raise_for_status(); self.c[i] = r.content; break
                except Exception:
                    if k == 2: raise
        return self.c[i]
    def readinto(self, b):
        n = min(len(b), self.size - self.pos); out = 0
        while out < n:
            i, off = divmod(self.pos, self.N)
            part = self.block(i)[off:off + n - out]
            b[out:out + len(part)] = part; out += len(part); self.pos += len(part)
        return out
def listing(year):
    out, token = [], ""
    while True:
        x = requests.get(f"{B}/?list-type=2&prefix=data/{year}/{token}", timeout=60).text
        out += [(k, int(s)) for k, s in re.findall(r"<Key>([^<]+\.nc)</Key>.*?<Size>(\d+)</Size>", x)]
        m = re.search(r"<NextContinuationToken>([^<]+)<", x)
        if not m: break
        token = "&continuation-token=" + requests.utils.quote(m.group(1))
    by_day = {}
    for k, s in out:
        d = re.search(r"_(\d{8})_", k).group(1)
        if d[6:] in DAYS: by_day[d] = (k, s)
    return by_day
def one(job):
    d, (k, size) = job
    try:
        with h5py.File(Remote(f"{B}/{k}", size), "r") as f:
            v = f["NDVI"]; lat = f["latitude"][:]; lon = f["longitude"][:]
            row = {"date": d}
            for m, pts in REGIONS.items():
                vals = []
                for la, lo in pts:
                    y, x = int(np.abs(lat - la).argmin()), int(np.abs(lon - lo).argmin())
                    a = v[0, y-6:y+7, x-6:x+7].astype(float)
                    a[a == v.attrs["_FillValue"][0]] = np.nan
                    a = a * v.attrs["scale_factor"][0]
                    a[(a < -0.1) | (a > 1)] = np.nan
                    if a.shape != (13, 13): raise ValueError(f"window {a.shape} grid {v.shape} lat {lat[[0,-1]]} lon {lon[[0,-1]]}")
                    vals.append(a)
                row[m] = np.stack(vals)
            return row
    except Exception as e:
        return {"date": d, "error": str(e)[:100]}
if __name__ == "__main__":
    jobs = {}
    for y in range(2000, 2027): jobs.update(listing(y))
    print("files", len(jobs), flush=True)
    with ProcessPoolExecutor(16) as ex:
        rows = list(ex.map(one, sorted(jobs.items()), chunksize=4))
    import pickle; pickle.dump(rows, open("ndvi_rows.pkl", "wb"))
    bad = [r for r in rows if "error" in r]; rows = [r for r in rows if "error" not in r]
    print("errors", len(bad), bad[:3], [b["date"] for b in bad][:60])
    mon = {}
    for r in rows: mon.setdefault(r["date"][:6], []).append(r)
    out = {}
    for ym, rs in mon.items():
        out[ym] = {m: float(np.nanmean(np.fmax.reduce([r[m] for r in rs]))) for m in REGIONS}
    df = pd.DataFrame(out).T; df.index = pd.to_datetime(df.index, format="%Y%m") + pd.offsets.MonthEnd(0)
    df.sort_index().to_csv("ndvi.csv"); print(df.sort_index().tail(3).round(3), len(df))
