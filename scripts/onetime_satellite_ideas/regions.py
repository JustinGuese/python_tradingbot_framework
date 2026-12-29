"""Regions for the remaining satellite ideas. Fetch with the soft-commodity scripts, from a data dir:
    PYTHONPATH=<this dir> python -P ../onetime_soft_commodities/fetch_power.py   (same for fetch_ndvi.py)
"""
VARS = ("PRECTOTCORR", "GWETROOT", "T2M", "T2M_MAX", "T2M_MIN", "WS50M")
REGIONS = {  # name: [(lat, lon), ...], approximate
    "almond_ca":   [(36.6, -120.0), (37.3, -120.5), (35.5, -119.5), (39.0, -122.0)],
    "olive_spain": [(37.8, -3.8), (37.7, -4.6), (37.3, -5.2)],
    "cattle_au":   [(-25.0, 148.0), (-23.0, 145.0), (-31.0, 148.0), (-29.0, 150.0)],
    "wind_us":     [(32.0, -101.0), (36.0, -99.0), (42.0, -95.0), (38.0, -99.0)],
    "cities_us":   [(40.7, -74.0), (41.9, -87.6), (29.8, -95.4), (33.7, -84.4)],
}
