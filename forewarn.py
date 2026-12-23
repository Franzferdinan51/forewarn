#!/usr/bin/env python3
"""
Forewarn — a house-point AI-vs-physics weather forecaster.

Pulls ECMWF's AIFS (the operational AI weather model) alongside NOAA's GFS
and HRRR for one configured point, compares them hour by hour, and flags
risk days *ahead* — the point is to be forewarned, not just informed.

Alerts and warnings still come from the NWS. This is a forecast layer only:
it never issues, replaces, or speaks for official warnings.

Zero dependencies (Python stdlib only). Data: Open-Meteo (free, keyless)
for model grids, NOAA/NWS for SPC convective outlooks.

Usage:
    python3 forewarn.py                 # summary for the next 7 days
    python3 forewarn.py --days 3        # shorter horizon
    python3 forewarn.py --json          # machine-readable output
    python3 forewarn.py --hours         # include the hourly detail table

Config: config.json next to this file, or FOREWARN_LAT / FOREWARN_LON /
FOREWARN_TZ environment variables. See config.example.json.
"""

import argparse
import json
import math
import os
import sys
import urllib.request
import urllib.error
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
OPEN_METEO = "https://api.open-meteo.com/v1/forecast"
SPC_BASE = "https://www.spc.noaa.gov/products/outlook"
UA = {"User-Agent": "forewarn/1.0 (personal weather research)"}

# Risk thresholds (US units). A day is flagged when any model crosses one,
# or when the models disagree with each other by more than the spread limit.
THRESH = {
    "gust_mph": 45.0,        # damaging-wind territory starts ~58; 45 = heads-up
    "gust_spread_mph": 20.0, # AIFS vs GFS gust disagreement
    "precip_in": 1.0,        # daily rain total worth planning around
    "cape": 1500.0,          # J/kg — moderate instability (GFS only; AIFS has none)
    "cape_with_precip": 800.0,
    "heat_f": 95.0,
    "cold_f": 10.0,
    "wind_chill_f": -5.0,
}


def load_config():
    cfg = {"lat": 39.7589, "lon": -84.1916, "tz": "America/New_York",
           "name": "Home"}
    path = os.path.join(HERE, "config.json")
    if os.path.exists(path):
        with open(path) as f:
            cfg.update(json.load(f))
    if os.environ.get("FOREWARN_LAT"):
        cfg["lat"] = float(os.environ["FOREWARN_LAT"])
    if os.environ.get("FOREWARN_LON"):
        cfg["lon"] = float(os.environ["FOREWARN_LON"])
    if os.environ.get("FOREWARN_TZ"):
        cfg["tz"] = os.environ["FOREWARN_TZ"]
    return cfg


def fetch_json(url, timeout=30):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def fetch_model(cfg, model, days):
    """Hourly series for one model from Open-Meteo. Returns dict of lists."""
    vars_ = ("temperature_2m,precipitation,precipitation_probability,"
             "wind_speed_10m,wind_gusts_10m,pressure_msl")
    if model.startswith("gfs"):
        vars_ += ",cape"
    url = (f"{OPEN_METEO}?latitude={cfg['lat']}&longitude={cfg['lon']}"
           f"&hourly={vars_}&models={model}&forecast_days={days}"
           f"&timezone={urllib.parse.quote(cfg['tz'])}"
           f"&wind_speed_unit=mph&temperature_unit=fahrenheit"
           f"&precipitation_unit=inch")
    data = fetch_json(url)
    return data.get("hourly", {})


def point_in_polygon(lon, lat, coords):
    """Ray-casting test against one polygon ring set (GeoJSON geometry)."""
    def ring_test(ring):
        inside = False
        n = len(ring)
        for i in range(n):
            x1, y1 = ring[i][0], ring[i][1]
            x2, y2 = ring[(i + 1) % n][0], ring[(i + 1) % n][1]
            if (y1 > lat) != (y2 > lat):
                x = x1 + (lat - y1) * (x2 - x1) / (y2 - y1)
                if lon < x:
                    inside = not inside
        return inside
    # coords is a list of polygons; each polygon is a list of rings.
    for poly in coords:
        if ring_test(poly[0]):
            # inside outer ring; check holes
            if not any(ring_test(hole) for hole in poly[1:]):
                return True
    return False


def spc_risk_for_point(cfg, day):
    """SPC categorical convective outlook label for the point, or None."""
    url = f"{SPC_BASE}/day{day}otlk_cat.nolyr.geojson"
    try:
        data = fetch_json(url, timeout=20)
    except Exception:
        return None
    best = None
    rank = {"TSTM": 1, "MRGL": 2, "SLGT": 3, "ENH": 4, "MDT": 5, "HIGH": 6}
    for feat in data.get("features", []):
        label = feat.get("properties", {}).get("LABEL")
        geom = feat.get("geometry") or {}
        coords = geom.get("coordinates") or []
        if geom.get("type") == "Polygon":
            coords = [coords]
        if label and coords and point_in_polygon(cfg["lon"], cfg["lat"], coords):
            if best is None or rank.get(label, 0) > rank.get(best, 0):
                best = label
    return best


def daily_rollup(hours_by_model):
    """Group each model's hourly series into per-day summaries."""
    days = {}
    for model, h in hours_by_model.items():
        times = h.get("time", [])
        for i, t in enumerate(times):
            d = t[:10]
            row = days.setdefault(d, {}).setdefault(model, {
                "gust_max": None, "precip": 0.0, "cape_max": 0.0,
                "temp_max": -999.0, "temp_min": 999.0, "hours": 0})
            g = h.get("wind_gusts_10m", [None] * len(times))[i]
            p = h.get("precipitation", [None] * len(times))[i]
            c = h.get("cape", [None] * len(times))[i] if h.get("cape") else None
            tp = h.get("temperature_2m", [None] * len(times))[i]
            if g is not None:
                row["gust_max"] = g if row["gust_max"] is None else max(row["gust_max"], g)
            if p is not None:
                row["precip"] += p
            if c is not None:
                row["cape_max"] = max(row["cape_max"], c)
            if tp is not None:
                row["temp_max"] = max(row["temp_max"], tp)
                row["temp_min"] = min(row["temp_min"], tp)
            row["hours"] += 1
    return days


def flag_day(date, models, spc_label):
    flags = []
    gusts = {m: r["gust_max"] for m, r in models.items()
             if r["hours"] and r["gust_max"] is not None}
    if gusts:
        top_model = max(gusts, key=gusts.get)
        if gusts[top_model] >= THRESH["gust_mph"]:
            flags.append(f"wind: gusts to {gusts[top_model]:.0f} mph ({top_model})")
        if len(gusts) > 1:
            spread = max(gusts.values()) - min(gusts.values())
            if spread >= THRESH["gust_spread_mph"]:
                flags.append(f"models split on wind: gust spread {spread:.0f} mph "
                             f"across {', '.join(sorted(gusts))}")
    for m, r in models.items():
        if r["precip"] >= THRESH["precip_in"]:
            flags.append(f"rain: {r['precip']:.2f} in on {m}")
        if r["temp_max"] >= THRESH["heat_f"]:
            flags.append(f"heat: high {r['temp_max']:.0f}F on {m}")
        if r["temp_min"] <= THRESH["cold_f"]:
            flags.append(f"cold: low {r['temp_min']:.0f}F on {m}")
    precips = {m: r["precip"] for m, r in models.items() if r["hours"]}
    if len(precips) > 1:
        spread = max(precips.values()) - min(precips.values())
        if spread >= 0.5:
            flags.append(f"models split on rain: daily totals spread "
                         f"{spread:.2f} in across {', '.join(sorted(precips))}")
    gfs = models.get("gfs_seamless") or models.get("ncep_hrrr_conus") or {}
    if gfs.get("cape_max", 0) >= THRESH["cape"]:
        flags.append(f"instability: CAPE to {gfs['cape_max']:.0f} J/kg (gfs)")
    elif (gfs.get("cape_max", 0) >= THRESH["cape_with_precip"]
          and gfs.get("precip", 0) >= 0.25):
        flags.append(f"instability: CAPE {gfs['cape_max']:.0f} J/kg with rain (gfs)")
    if spc_label in ("SLGT", "ENH", "MDT", "HIGH"):
        flags.append(f"SPC convective outlook: {spc_label}")
    return flags


def main():
    ap = argparse.ArgumentParser(description="Forewarn — AI-vs-physics house forecast")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--hours", action="store_true")
    args = ap.parse_args()

    cfg = load_config()
    models_wanted = ["ecmwf_aifs025_single", "gfs_seamless", "ncep_hrrr_conus"]
    hours_by_model, errors = {}, {}
    for m in models_wanted:
        try:
            h = fetch_model(cfg, m, min(args.days, 3) if m == "ncep_hrrr_conus" else args.days)
            if h.get("time"):
                hours_by_model[m] = h
            else:
                errors[m] = "empty response"
        except Exception as e:  # one model down must not sink the run
            errors[m] = str(e)[:120]

    if not hours_by_model:
        print("forewarn: all model fetches failed", file=sys.stderr)
        for m, e in errors.items():
            print(f"  {m}: {e}", file=sys.stderr)
        return 1

    spc = {}
    for day in (1, 2, 3):
        if day <= args.days:
            spc[day] = spc_risk_for_point(cfg, day)

    rollup = daily_rollup(hours_by_model)
    out_days = []
    for i, date in enumerate(sorted(rollup)):
        spc_label = spc.get(i + 1) if i < 3 else None
        flags = flag_day(date, rollup[date], spc_label)
        out_days.append({"date": date, "models": rollup[date],
                         "spc": spc_label, "flags": flags})

    result = {
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "point": {"name": cfg["name"], "lat": cfg["lat"], "lon": cfg["lon"],
                  "tz": cfg["tz"]},
        "models_ok": sorted(hours_by_model),
        "models_failed": errors,
        "days": out_days,
    }

    if args.json:
        print(json.dumps(result, indent=2))
        return 0

    print(f"FOREWARN — {cfg['name']} ({cfg['lat']}, {cfg['lon']}) — next {args.days} days")
    print(f"models: {', '.join(result['models_ok'])}"
          + (f"  | failed: {', '.join(errors)}" if errors else ""))
    print("alerts/warnings: NWS only — this is a forecast layer.\n")
    any_flags = False
    for d in out_days:
        g = {m: r["gust_max"] for m, r in d["models"].items()
             if r["gust_max"] is not None}
        pr = {m: round(r["precip"], 2) for m, r in d["models"].items()}
        hi = max(r["temp_max"] for r in d["models"].values())
        lo = min(r["temp_min"] for r in d["models"].values())
        line = (f"{d['date']}  hi {hi:.0f}F lo {lo:.0f}F  "
                f"gusts {min(g.values()):.0f}-{max(g.values()):.0f} mph  "
                f"rain {min(pr.values()):.2f}-{max(pr.values()):.2f} in")
        if d["spc"]:
            line += f"  SPC {d['spc']}"
        print(line)
        for f in d["flags"]:
            any_flags = True
            print(f"    ! {f}")
    if not any_flags:
        print("\nno risk flags in the horizon — models agree it's quiet.")
    else:
        print("\nforewarned is forearmed: flags above are days-ahead signals, "
              "not warnings.")
    if args.hours:
        print("\nhourly detail available in --json output (hourly series per model).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
