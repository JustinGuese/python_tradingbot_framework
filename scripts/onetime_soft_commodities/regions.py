"""Run from a data directory: fetch_power.py, fetch_ndvi.py, then analyze.py and robust.py."""
REGIONS = {  # market: [(lat, lon), ...] main growing areas, approximate
 "cocoa_westafrica": [(5.8,-6.6), (6.9,-6.45), (5.0,-6.6), (6.7,-3.5), (6.7,-1.6), (6.2,-2.5)],
 "coffee_brazil":    [(-21.55,-45.4), (-21.3,-46.7), (-18.9,-47.0), (-20.5,-47.4)],
 "coffee_vietnam":   [(12.7,108.1), (11.9,108.1), (13.9,108.0), (12.0,107.7)],
}
