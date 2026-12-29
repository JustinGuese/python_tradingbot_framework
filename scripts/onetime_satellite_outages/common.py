"""Sites, date ranges and documented outages. Run the scripts from an empty data directory."""
SITES = {  # name: (lat, lon, first_month, last_month)
 "PointLisas": (10.40, -61.48, "2025-01", "2026-12"),
 "Mesaieed":   (24.91, 51.57, "2025-01", "2026-12"),
 "RasLaffan":  (25.90, 51.55, "2025-01", "2026-12"),
 "AbuQir":     (31.27, 30.09, "2024-07", "2025-12"),
 "Pulawy":     (51.465, 21.965, "2021-07", "2023-06"),
 "Jonava":     (55.08, 24.34, "2021-07", "2023-06"),
 "Yazoo":      (32.903, -90.379, "2024-07", "2026-12"),
 "CityCtrl":   (52.52, 13.40, "2025-01", "2025-12"),
 "FarmCtrl":   (42.45, -96.20, "2025-01", "2025-12"),
}
# (start, end) of the documented outage; end None = still down / unknown
EVENTS = {"PointLisas": ("2025-10-23", None), "Mesaieed": ("2026-03-04", "2026-04-15"),
          "RasLaffan": ("2026-03-02", "2026-04-15"), "AbuQir": ("2025-06-13", "2025-06-29"),
          "Pulawy": ("2022-08-23", "2022-10-15"), "Jonava": ("2022-09-01", "2022-11-30"),
          "Yazoo": ("2025-11-05", None)}
def months(a, b):
    y, m = map(int, a.split("-"))
    while f"{y}-{m:02d}" <= b:
        yield y, m
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
