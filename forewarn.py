#!/usr/bin/env python3
"""
Forewarn — a house-point AI-vs-physics weather forecaster.

Pulls ECMWF's AIFS (the operational AI weather model) alongside NOAA's GFS
and HRRR for one configured point, compares them hour by hour, and flags
risk days *ahead* — the point is to be forewarned, not just informed.

Predictive layers: 51- and 30-member ensembles (ECMWF IFS ENS, ECMWF AIFS
ENS, NOAA GEFS) give per-day probabilities of crossing the thresholds that
matter (gusts 40/58 mph, rain 0.5/1 in); a transparent 0-100 risk score
ranks every day in the horizon; pressure-fall and river-gauge trends show
which way things are moving, not just where they are.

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



def _series_by_date(values, tz):
    """Bucket an NWS gridpoint value series into {local-date: [values]}."""
    from zoneinfo import ZoneInfo
    zone = ZoneInfo(tz)
    out = {}
    for v in values or []:
        vt = (v.get("validTime") or "").split("/")[0]
        if not vt:
            continue
        try:
            dt = datetime.fromisoformat(vt.replace("Z", "+00:00"))
        except ValueError:
            continue
        d = dt.astimezone(zone).date().isoformat()
        if v.get("value") is not None:
            out.setdefault(d, []).append(v["value"])
    return out



ENSEMBLE_API = "https://ensemble-api.open-meteo.com/v1/ensemble"
# model -> (members with gusts, members with precip)
ENSEMBLE_MODELS = {
    "ecmwf_ifs025_ensemble": (True, True),    # 51 members, all fields
    "ecmwf_aifs025_ensemble": (False, True),  # 51 members, precip only
    "ncep_gefs025": (True, True),             # 30 members, all fields
}


def fetch_ensembles(cfg, days):
    """Per-day exceedance probabilities from the big ensembles.

    For every member: daily gust max and daily rain total. The forecast is
    then a probability, not a single line: P(gust >= 40), P(gust >= 58),
    P(rain >= 0.5 in), P(rain >= 1 in) for each day in the horizon."""
    out = {}
    for model, (has_gust, has_precip) in ENSEMBLE_MODELS.items():
        vars_ = []
        if has_gust:
            vars_.append("wind_gusts_10m")
        if has_precip:
            vars_.append("precipitation")
        url = (f"{ENSEMBLE_API}?latitude={cfg['lat']}&longitude={cfg['lon']}"
               f"&hourly={','.join(vars_)}&models={model}"
               f"&forecast_days={days}"
               f"&timezone={urllib.parse.quote(cfg['tz'])}"
               f"&wind_speed_unit=mph&precipitation_unit=inch")
        try:
            data = fetch_json(url, timeout=40)
        except Exception:
            continue
        h = data.get("hourly", {})
        times = h.get("time", [])
        if not times:
            continue
        def member_keys(base):
            return [k for k in h if k == base or k.startswith(base + "_member")]
        per_day = {}
        for base, kind in (("wind_gusts_10m", "gust"), ("precipitation", "precip")):
            if base not in vars_:
                continue
            for key in member_keys(base):
                series = h[key]
                daily = {}
                for i, t in enumerate(times):
                    v = series[i] if i < len(series) else None
                    if v is None:
                        continue
                    d = t[:10]
                    if kind == "gust":
                        daily[d] = max(daily.get(d, 0.0), v)
                    else:
                        daily[d] = daily.get(d, 0.0) + v
                for d, v in daily.items():
                    per_day.setdefault(d, {}).setdefault(kind, []).append(v)
        for d, kinds in per_day.items():
            row = out.setdefault(d, {})
            if "gust" in kinds:
                g = kinds["gust"]
                row.setdefault("gust_members", []).extend(g)
            if "precip" in kinds:
                p = kinds["precip"]
                row.setdefault("precip_members", []).extend(p)
    for d, row in out.items():
        g = row.pop("gust_members", [])
        p = row.pop("precip_members", [])
        if g:
            row["p_gust40"] = sum(1 for x in g if x >= 40) / len(g)
            row["p_gust58"] = sum(1 for x in g if x >= 58) / len(g)
            row["gust_members"] = len(g)
        if p:
            row["p_rain05"] = sum(1 for x in p if x >= 0.5) / len(p)
            row["p_rain1"] = sum(1 for x in p if x >= 1.0) / len(p)
            row["precip_members"] = len(p)
    return out


def pressure_falls(hours_by_model, tz):
    """Max 6-hour pressure fall per local date (storm-deepening signal),
    from the first model that carries pressure_msl."""
    for model in ("ecmwf_ifs025", "ecmwf_aifs025_single", "gfs_seamless"):
        h = hours_by_model.get(model) or {}
        p = h.get("pressure_msl") or []
        times = h.get("time", [])
        if len(p) < 7:
            continue
        out = {}
        for i in range(len(p) - 6):
            if p[i] is None or p[i + 6] is None:
                continue
            fall = p[i] - p[i + 6]
            d = times[i][:10]
            out[d] = max(out.get(d, 0.0), fall)
        if out:
            return out
    return {}


def risk_score(models, spc_label, ens, pfall):
    """Transparent 0-100 day risk score. Every point is explainable from
    the flags; the score only ranks days against each other."""
    score = 0.0
    gusts = [r["gust_max"] for r in models.values() if r["gust_max"] is not None]
    if gusts:
        score += min(30.0, max(0.0, max(gusts) - 30.0))
    precips = [r["precip"] for r in models.values()]
    if precips:
        score += min(15.0, max(precips) * 10.0)
    gfs = models.get("gfs_seamless") or {}
    cape = gfs.get("cape_max", 0)
    if cape >= 2500:
        score += 10
    elif cape >= 1500:
        score += 7
    elif cape >= 800 and gfs.get("precip", 0) >= 0.25:
        score += 4
    score += {"MRGL": 3, "SLGT": 8, "ENH": 14, "MDT": 20, "HIGH": 25}.get(
        spc_label or "", 0)
    if ens:
        score += ens.get("p_gust58", 0) * 25
        score += ens.get("p_gust40", 0) * 10
        score += ens.get("p_rain1", 0) * 10
    if len(gusts) > 1 and max(gusts) - min(gusts) >= THRESH["gust_spread_mph"]:
        score += 5
    if pfall >= 8:
        score += 5
    score = min(100.0, score)
    label = ("high" if score >= 60 else "elevated" if score >= 35
             else "watch" if score >= 15 else "quiet")
    return round(score), label


def fetch_nws(cfg):
    """NWS layer: nearest-station observation (ground truth), gridpoint gust
    voters, active alert count, and the county FIPS for the FEMA lookup.
    Display/context only — warnings remain the NWS's own products."""
    out = {"obs": None, "gust_by_date": {}, "pot40_by_date": {},
           "alerts": [], "county_fips": None, "state": None}
    base = "https://api.weather.gov"
    pt = fetch_json(f"{base}/points/{cfg['lat']},{cfg['lon']}", timeout=20)
    props = pt["properties"]
    county_url = props.get("county") or ""
    if "/county/" in county_url:
        code = county_url.rsplit("/", 1)[-1]  # e.g. OHC113
        out["state"] = code[:2]
        out["county_fips"] = code[3:]
    try:
        stations = fetch_json(props["observationStations"], timeout=20)
        sid = stations["features"][0]["properties"]["stationIdentifier"]
        obs = fetch_json(f"{base}/stations/{sid}/observations/latest",
                         timeout=20)["properties"]
        def f_temp(c):
            return None if c is None else c * 9.0 / 5.0 + 32.0
        def mph(kmh):
            return None if kmh is None else kmh * 0.621371
        out["obs"] = {
            "station": sid,
            "text": obs.get("textDescription"),
            "temp_f": f_temp((obs.get("temperature") or {}).get("value")),
            "wind_mph": mph((obs.get("windSpeed") or {}).get("value")),
            "gust_mph": mph((obs.get("windGust") or {}).get("value")),
            "time": obs.get("timestamp"),
        }
    except Exception:
        pass
    try:
        grid = fetch_json(
            f"{base}/gridpoints/{props['gridId']}/{props['gridX']},{props['gridY']}",
            timeout=25)["properties"]
        gusts = _series_by_date(grid.get("windGust", {}).get("values"), cfg["tz"])
        out["gust_by_date"] = {d: max(v) * 0.621371 for d, v in gusts.items()}
        pot = _series_by_date(
            grid.get("potentialOf40mphWindGusts", {}).get("values"), cfg["tz"])
        out["pot40_by_date"] = {d: max(v) for d, v in pot.items()}
    except Exception:
        pass
    try:
        alerts = fetch_json(
            f"{base}/alerts/active?point={cfg['lat']},{cfg['lon']}", timeout=20)
        out["alerts"] = [f["properties"].get("event")
                          for f in alerts.get("features", [])]
    except Exception:
        pass
    return out


def fetch_usgs(cfg):
    """Nearest active USGS stream gauge with live data (gage height and
    discharge) — the local flood early-warning layer."""
    import urllib.parse as _up
    bbox = (f"{cfg['lon'] - 0.18:.2f},{cfg['lat'] - 0.12:.2f},"
            f"{cfg['lon'] + 0.18:.2f},{cfg['lat'] + 0.12:.2f}")
    url = ("https://waterservices.usgs.gov/nwis/site/?format=rdb"
           f"&bBox={bbox}&parameterCd=00065,00060&hasDataTypeCd=iv"
           "&siteStatus=active")
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=25) as r:
        txt = r.read().decode("utf-8", "replace")
    lines = [l for l in txt.splitlines() if l and not l.startswith("#")]
    header = lines[0].split("\t")
    idx = {n: i for i, n in enumerate(header)}
    best = None
    for line in lines[2:]:
        f = line.split("\t")
        try:
            glat, glon = float(f[idx["dec_lat_va"]]), float(f[idx["dec_long_va"]])
        except (ValueError, KeyError):
            continue
        dist = math.hypot(glat - cfg["lat"], glon - cfg["lon"])
        if best is None or dist < best[0]:
            best = (dist, f[idx["site_no"]], f[idx["station_nm"]])
    if not best:
        return None
    _, site, name = best
    iv_url = ("https://waterservices.usgs.gov/nwis/iv/?format=json"
              f"&sites={site}&parameterCd=00065,00060&period=PT12H")
    data = fetch_json(iv_url, timeout=25)
    vals, trend = {}, None
    for ts in data.get("value", {}).get("timeSeries", []):
        code = ts["variable"]["variableCode"][0]["value"]
        series = ts.get("values", [{}])[0].get("value", [])
        if series:
            vals[code] = series[-1]["value"]
            if code == "00065" and len(series) > 1:
                try:
                    delta = float(series[-1]["value"]) - float(series[0]["value"])
                    trend = ("rising" if delta > 0.05 else
                             "falling" if delta < -0.05 else "steady")
                    trend = f"{trend} ({delta:+.2f} ft / 12 h)"
                except ValueError:
                    trend = None
    return {"site": site, "name": name, "gage_ft": vals.get("00065"),
            "flow_cfs": vals.get("00060"), "trend": trend}


def fetch_fema(state, county_fips):
    """OpenFEMA: most recent disaster declarations for the county — the
    historical-risk context layer (what has actually hurt this county)."""
    if not state or not county_fips:
        return None
    import urllib.parse as _up
    params = {"$filter": f"state eq '{state}'",
              "$orderby": "declarationDate desc", "$top": "300",
              "$select": "disasterNumber,incidentType,declarationDate,"
                         "declarationTitle,fipsCountyCode",
              "$format": "json"}
    url = ("https://www.fema.gov/api/open/v2/DisasterDeclarationsSummaries?"
           + _up.urlencode(params))
    data = fetch_json(url, timeout=25)
    rows = [r for r in data.get("DisasterDeclarationsSummaries", [])
            if str(r.get("fipsCountyCode")) == str(int(county_fips))]
    if not rows:
        return {"count_in_window": 0, "latest": None}
    latest = rows[0]
    return {"count_in_window": len(rows),
            "latest": {"date": (latest.get("declarationDate") or "")[:10],
                       "type": latest.get("incidentType"),
                       "title": latest.get("declarationTitle")}}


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
    ap.add_argument("--days", type=int, default=10)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--hours", action="store_true")
    args = ap.parse_args()

    cfg = load_config()
    models_wanted = ["ecmwf_aifs025_single", "ecmwf_ifs025",
                     "gfs_seamless", "ncep_hrrr_conus"]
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

    # Public-source context layers. Each is independent: a failure in one
    # never sinks the run.
    nws, usgs, fema = None, None, None
    try:
        nws = fetch_nws(cfg)
    except Exception:
        nws = None
    try:
        usgs = fetch_usgs(cfg)
    except Exception:
        usgs = None
    if nws and nws.get("state"):
        try:
            fema = fetch_fema(nws["state"], nws.get("county_fips"))
        except Exception:
            fema = None

    try:
        ensembles = fetch_ensembles(cfg, args.days)
    except Exception:
        ensembles = {}
    pfalls = pressure_falls(hours_by_model, cfg["tz"])

    rollup = daily_rollup(hours_by_model)
    out_days = []
    for i, date in enumerate(sorted(rollup)):
        spc_label = spc.get(i + 1) if i < 3 else None
        flags = flag_day(date, rollup[date], spc_label)
        ens = ensembles.get(date, {})
        if ens.get("p_gust58", 0) >= 0.2:
            flags.append(f"ensemble: {ens['p_gust58']:.0%} of members gust "
                         f">= 58 mph (damaging)")
        if ens.get("p_rain1", 0) >= 0.3:
            flags.append(f"ensemble: {ens['p_rain1']:.0%} of members drop "
                         f">= 1 in of rain")
        pf = pfalls.get(date, 0.0)
        if pf >= 8:
            flags.append(f"pressure falling fast: {pf:.0f} hPa in 6 h "
                         f"(deepening system)")
        score, label = risk_score(rollup[date], spc_label, ens, pf)
        out_days.append({"date": date, "models": rollup[date],
                         "spc": spc_label, "flags": flags,
                         "ensemble": ens, "pressure_fall_6h_hpa": round(pf, 1),
                         "risk_score": score, "risk_label": label})

    result = {
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "point": {"name": cfg["name"], "lat": cfg["lat"], "lon": cfg["lon"],
                  "tz": cfg["tz"]},
        "context": {"nws": nws, "usgs": usgs, "fema": fema},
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
    print("alerts/warnings: NWS only — this is a forecast layer.")
    if nws and nws.get("obs"):
        o = nws["obs"]
        bits = [f"ground truth {o['station']}"]
        if o.get("text"):
            bits.append(o["text"])
        if o.get("temp_f") is not None:
            bits.append(f"{o['temp_f']:.0f}F")
        if o.get("wind_mph") is not None:
            bits.append(f"wind {o['wind_mph']:.0f} mph")
        if o.get("gust_mph") is not None:
            bits.append(f"gusting {o['gust_mph']:.0f}")
        print("  " + " | ".join(bits))
    if nws and nws.get("alerts"):
        print(f"  NWS alerts active for this point: "
              f"{', '.join(nws['alerts'])}")
    if usgs:
        bits = [f"river gauge {usgs['name']} (USGS {usgs['site']})"]
        if usgs.get("gage_ft") is not None:
            bits.append(f"gage {usgs['gage_ft']} ft")
        if usgs.get("flow_cfs") is not None:
            bits.append(f"flow {usgs['flow_cfs']} cfs")
        if usgs.get("trend"):
            bits.append(usgs["trend"])
        print("  " + " | ".join(bits))
    if fema and fema.get("latest"):
        l = fema["latest"]
        print(f"  FEMA history for this county: latest declaration "
              f"{l['date']} — {l['type']} ({l['title']})")
    print()
    flagged = [d for d in out_days if d["flags"]]
    if flagged:
        peak = max(out_days, key=lambda d: d["risk_score"])
        print(f"outlook: first flagged day {flagged[0]['date']} — "
              f"peak risk {peak['date']} ({peak['risk_label']}, "
              f"{peak['risk_score']}/100)\n")
    any_flags = False
    for d in out_days:
        g = {m: r["gust_max"] for m, r in d["models"].items()
             if r["gust_max"] is not None}
        pr = {m: round(r["precip"], 2) for m, r in d["models"].items()}
        hi = max(r["temp_max"] for r in d["models"].values())
        lo = min(r["temp_min"] for r in d["models"].values())
        line = (f"{d['date']}  [{d['risk_label']} {d['risk_score']}]  "
                f"hi {hi:.0f}F lo {lo:.0f}F  "
                f"gusts {min(g.values()):.0f}-{max(g.values()):.0f} mph  "
                f"rain {min(pr.values()):.2f}-{max(pr.values()):.2f} in")
        ens = d.get("ensemble") or {}
        probs = []
        if "p_gust58" in ens:
            probs.append(f"P(gust58) {ens['p_gust58']:.0%}")
        if "p_gust40" in ens:
            probs.append(f"P(gust40) {ens['p_gust40']:.0%}")
        if "p_rain1" in ens:
            probs.append(f"P(rain1in) {ens['p_rain1']:.0%}")
        if probs:
            line += "  | ens " + " ".join(probs)
        if d["spc"]:
            line += f"  SPC {d['spc']}"
        if nws and d["date"] in (nws.get("gust_by_date") or {}):
            line += f"  | NWS gusts to {nws['gust_by_date'][d['date']]:.0f} mph"
            pot = (nws.get("pot40_by_date") or {}).get(d["date"])
            if pot is not None:
                line += f" (40+ mph potential {pot:.0f}%)"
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
