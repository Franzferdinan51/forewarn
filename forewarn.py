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
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
OPEN_METEO = "https://api.open-meteo.com/v1/forecast"
SPC_BASE = "https://www.spc.noaa.gov/products/outlook"
# API etiquette (see README "API etiquette"): every source here is a free
# public service. Forewarn identifies itself honestly, throttles its
# request rate, honors Retry-After, and caches — it is built to stay a
# rounding error on their traffic, forever.
UA = {"User-Agent": "Forewarn/1.9 (github.com/Franzferdinan51/forewarn; "
                    "personal, non-commercial)"}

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


import threading
import time as _time

_REQ_LOCK = threading.Lock()
_LAST_REQ = [0.0]
MIN_GAP_S = 0.25  # global client-side throttle across all sources
CACHE_DIR = os.path.join(os.path.expanduser("~"), ".cache", "forewarn")


def _throttle():
    with _REQ_LOCK:
        wait = MIN_GAP_S - (_time.monotonic() - _LAST_REQ[0])
        if wait > 0:
            _time.sleep(wait)
        _LAST_REQ[0] = _time.monotonic()


def _cache_path(url):
    import hashlib
    return os.path.join(
        CACHE_DIR, hashlib.sha256(url.encode()).hexdigest()[:24] + ".json")


def fetch_json(url, timeout=30, cache_ttl=0):
    """GET JSON politely: optional disk cache (seconds), a global rate
    throttle, and retries that honor Retry-After on 429/503 (max 3 tries,
    backoff capped at 30 s). Raises the last error if all tries fail."""
    if cache_ttl:
        try:
            p = _cache_path(url)
            if _time.time() - os.path.getmtime(p) < cache_ttl:
                with open(p) as f:
                    return json.load(f)
        except (OSError, ValueError):
            pass
    data, last_err = None, None
    for attempt in range(3):
        _throttle()
        req = urllib.request.Request(url, headers=UA)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.load(r)
            break
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code not in (429, 502, 503) or attempt == 2:
                raise
            retry_after = e.headers.get("Retry-After") if e.headers else None
            try:
                delay = float(retry_after)
            except (TypeError, ValueError):
                delay = 2.0 * (attempt + 1)
            _time.sleep(min(delay, 30.0))
        except Exception as e:
            last_err = e
            if attempt == 2:
                raise
            _time.sleep(1.0 * (attempt + 1))
    if data is None:
        raise last_err
    if cache_ttl:
        try:
            os.makedirs(CACHE_DIR, exist_ok=True)
            tmp = _cache_path(url) + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.replace(tmp, _cache_path(url))
        except OSError:
            pass
    return data


def fetch_model(cfg, model, days):
    """Hourly series for one model from Open-Meteo. Returns dict of lists."""
    vars_ = ("temperature_2m,precipitation,precipitation_probability,"
             "wind_speed_10m,wind_gusts_10m,pressure_msl,"
             "snowfall,dew_point_2m,relative_humidity_2m,visibility,"
             "cloud_cover")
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
        data = fetch_json(url, timeout=20, cache_ttl=1800)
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
# model -> (gusts, precip, snowfall) availability per member feed
ENSEMBLE_MODELS = {
    "ecmwf_ifs025_ensemble": (True, True, True),    # 51 members, all fields
    "ecmwf_aifs025_ensemble": (False, True, False),  # 51 members, precip only
    "ncep_gefs025": (True, True, True),             # 30 members, all fields
}


def fetch_ensembles(cfg, days):
    """Per-day exceedance probabilities from the big ensembles.

    For every member: daily gust max and daily rain total. The forecast is
    then a probability, not a single line: P(gust >= 40), P(gust >= 58),
    P(rain >= 0.5 in), P(rain >= 1 in) for each day in the horizon."""
    out = {}
    for model, (has_gust, has_precip, has_snow) in ENSEMBLE_MODELS.items():
        vars_ = []
        if has_gust:
            vars_.append("wind_gusts_10m")
        if has_precip:
            vars_.append("precipitation")
        if has_snow:
            vars_.append("snowfall")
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
        for base, kind in (("wind_gusts_10m", "gust"), ("precipitation", "precip"),
                           ("snowfall", "snow")):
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
                    else:  # precip and snow accumulate
                        daily[d] = daily.get(d, 0.0) + v
                for d, v in daily.items():
                    per_day.setdefault(d, {}).setdefault(kind, []).append(v)
        for d, kinds in per_day.items():
            row = out.setdefault(d, {})
            if "gust" in kinds:
                row.setdefault("gust_members", []).extend(kinds["gust"])
            if "precip" in kinds:
                row.setdefault("precip_members", []).extend(kinds["precip"])
            if "snow" in kinds:
                row.setdefault("snow_members", []).extend(kinds["snow"])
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
        sn = row.pop("snow_members", [])
        if sn:
            row["p_snow2"] = sum(1 for x in sn if x >= 2.0) / len(sn)
            row["p_snow6"] = sum(1 for x in sn if x >= 6.0) / len(sn)
            row["snow_members"] = len(sn)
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
    snows = [r["snow"] for r in models.values()]
    if snows and max(snows) >= 6.0:
        score += 20
    elif snows and max(snows) >= 2.0:
        score += 10
    if any(r["fzra_hours"] >= 2 for r in models.values()):
        score += 12
    if any(r["temp_min"] <= 15.0 for r in models.values()):
        score += 6
    if any(r["fog_hours"] >= 2 for r in models.values()):
        score += 3
    if ens:
        score += ens.get("p_snow6", 0) * 15
        score += ens.get("p_snow2", 0) * 8
    if pfall >= 8:
        score += 5
    score = min(100.0, score)
    label = ("high" if score >= 60 else "elevated" if score >= 35
             else "watch" if score >= 15 else "quiet")
    return round(score), label



def fetch_air(cfg):
    """CAMS air quality for the point: current US AQI and PM2.5."""
    url = ("https://air-quality-api.open-meteo.com/v1/air-quality"
           f"?latitude={cfg['lat']}&longitude={cfg['lon']}"
           "&current=us_aqi,pm2_5,pm10&domains=cams_global")
    data = fetch_json(url, timeout=20, cache_ttl=1800)
    cur = data.get("current") or {}
    return {"us_aqi": cur.get("us_aqi"), "pm2_5": cur.get("pm2_5"),
            "pm10": cur.get("pm10"), "time": cur.get("time")}


def fetch_space():
    """NOAA SWPC planetary K-index — the space-weather line (geomagnetic
    storm watch: Kp >= 5 is a G1+ storm)."""
    data = fetch_json(
        "https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json",
        timeout=20, cache_ttl=900)
    if isinstance(data, list) and data:
        last = data[-1]
        return {"kp": last.get("Kp"), "time_tag": last.get("time_tag")}
    return None



# Surrounding cities used for storm pathing. Weather here mostly arrives
# from the west and southwest, so the ring watches those approaches: when
# the line lights up in Evansville / Indianapolis / Louisville first, its
# onset times give a lead time and a rough motion for home.
RING = [
    ("Evansville IN", 38.0406, -87.5873),
    ("Indianapolis IN", 39.7684, -86.1581),
    ("Louisville KY", 38.2527, -85.7585),
    ("Lexington KY", 38.0406, -84.5037),
    ("Cincinnati OH", 39.1031, -84.5120),
    ("Fort Wayne IN", 41.0793, -85.1394),
    ("Columbus OH", 39.9612, -82.9988),
]


def _haversine_mi(lat1, lon1, lat2, lon2):
    import math
    r = 3958.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _bearing_deg(lat1, lon1, lat2, lon2):
    import math
    dl = math.radians(lon2 - lon1)
    p1, p2 = math.radians(lat1), math.radians(lat2)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


_COMPASS = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]


def fetch_pathing(cfg, hours_ahead=24):
    """Model-derived storm pathing: one GFS call for home + the ring of
    surrounding cities. Per point: precip onset hour, peak gust and when.
    Onset differences give home a lead time and a rough storm motion."""
    points = [("Home", cfg["lat"], cfg["lon"])] + RING
    lats = ",".join(str(p[1]) for p in points)
    lons = ",".join(str(p[2]) for p in points)
    url = (f"{OPEN_METEO}?latitude={lats}&longitude={lons}"
           "&hourly=precipitation,wind_gusts_10m&models=gfs_seamless"
           f"&forecast_days=2&timezone={urllib.parse.quote(cfg['tz'])}"
           "&wind_speed_unit=mph&precipitation_unit=inch")
    data = fetch_json(url, timeout=30)
    if isinstance(data, dict):
        data = [data]
    # Open-Meteo returns naive local wall times for a named timezone;
    # compare in the same frame.
    now = datetime.now(ZoneInfo(cfg["tz"])).replace(tzinfo=None)
    out = []
    for (name, plat, plon), resp in zip(points, data):
        h = resp.get("hourly", {})
        times = h.get("time", [])
        precip = h.get("precipitation") or []
        gusts = h.get("wind_gusts_10m") or []
        onset = None
        peak_gust, peak_gust_t = None, None
        for i, t in enumerate(times):
            try:
                tt = datetime.fromisoformat(t)
            except ValueError:
                continue
            delta_h = (tt - now).total_seconds() / 3600.0
            if delta_h < -0.5 or delta_h > hours_ahead:
                continue
            if onset is None and i < len(precip) and precip[i] is not None \
                    and precip[i] >= 0.05:
                onset = t
            if i < len(gusts) and gusts[i] is not None and \
                    (peak_gust is None or gusts[i] > peak_gust):
                peak_gust, peak_gust_t = gusts[i], t
        out.append({"name": name, "lat": plat, "lon": plon,
                    "dist_mi": round(_haversine_mi(cfg["lat"], cfg["lon"],
                                                   plat, plon)),
                    "onset": onset, "peak_gust": peak_gust,
                    "peak_gust_time": peak_gust_t})
    home = out[0] if out else None
    motion = None
    if home and home["onset"]:
        # earliest upstream onset (any ring point that lights up first)
        earlier = [p for p in out[1:] if p["onset"] and p["onset"] < home["onset"]]
        if earlier:
            first = min(earlier, key=lambda p: p["onset"])
            dh = (datetime.fromisoformat(home["onset"])
                  - datetime.fromisoformat(first["onset"])).total_seconds() / 3600.0
            if dh > 0:
                dist = _haversine_mi(first["lat"], first["lon"],
                                     cfg["lat"], cfg["lon"])
                brg = _bearing_deg(first["lat"], first["lon"],
                                   cfg["lat"], cfg["lon"])
                motion = {"from": first["name"], "lead_hours": round(dh, 1),
                          "speed_mph": round(dist / dh),
                          "toward": _COMPASS[round(brg / 45) % 8]}
    return {"points": out, "motion": motion}


def fetch_upstream():
    """Live upstream truth: NWS warnings in progress in the states weather
    travels through to get here, plus SPC storm reports so far today."""
    alerts = []
    try:
        data = fetch_json(
            "https://api.weather.gov/alerts/active?status=actual"
            "&message_type=alert&area=IL,IN,KY,OH", timeout=25, cache_ttl=120)
        for f in data.get("features", []):
            p = f.get("properties", {})
            ev = p.get("event", "")
            if ev in ("Tornado Warning", "Severe Thunderstorm Warning",
                      "Flash Flood Warning", "Tornado Watch",
                      "Severe Thunderstorm Watch"):
                alerts.append({"event": ev, "area": p.get("areaDesc", ""),
                               "expires": p.get("expires") or p.get("ends")})
    except Exception:
        alerts = []
    reports = []
    try:
        _throttle()
        req = urllib.request.Request(
            "https://www.spc.noaa.gov/climo/reports/today.csv",
            headers=UA)
        text = urllib.request.urlopen(req, timeout=25).read().decode(
            "utf-8", "replace")
        # today.csv is three stacked CSVs (tornado / wind / hail), each
        # with its own header row naming the magnitude column.
        import csv, io
        section = None  # (type label, magnitude column)
        for row in csv.reader(io.StringIO(text)):
            if not row or len(row) < 8:
                continue
            if row[0] == "Time":
                if row[1] == "F_Scale":
                    section = ("Tornado", 1)
                elif row[1] == "Speed":
                    section = ("Wind", 1)
                elif row[1] == "Size":
                    section = ("Hail", 1)
                continue
            if section is None:
                continue
            st = (row[4] or "").strip()
            if st not in ("IN", "KY", "IL", "OH"):
                continue
            try:
                lat = float(row[5])
                lon = float(row[6])
            except ValueError:
                continue
            mag = row[section[1]]
            if section[0] == "Wind" and mag not in ("", "UNK"):
                mag = f"{mag} mph"
            elif section[0] == "Hail" and mag not in ("", "UNK"):
                mag = f"{mag} in"
            reports.append({
                "time": row[0], "type": section[0], "magnitude": mag,
                "location": row[2], "county": row[3], "state": st,
                "lat": lat, "lon": lon,
                "comments": (row[7] or "")[:140]})
    except Exception:
        reports = []
    return {"alerts": alerts, "reports": reports}



def fetch_aviation(station="KDAY"):
    """NOAA aviationweather.gov — a direct NOAA pipe independent of the
    NWS API: latest METAR (observed) and TAF (the airport forecast, with
    its own gust calls and timing) for the nearest airport."""
    out = {"station": station, "metar": None, "taf_gust_mph": None,
           "taf_raw": None}
    base = "https://aviationweather.gov/api/data"
    try:
        m = fetch_json(f"{base}/metar?ids={station}&format=json",
                       timeout=20, cache_ttl=300)
        if m:
            out["metar"] = {"raw": m[0].get("rawOb"),
                            "temp_c": m[0].get("temp"),
                            "wind_kt": m[0].get("wspd"),
                            "gust_kt": m[0].get("wgst"),
                            "report_time": m[0].get("reportTime")}
    except Exception:
        pass
    try:
        t = fetch_json(f"{base}/taf?ids={station}&format=json",
                       timeout=20, cache_ttl=1800)
        if t:
            raw = t[0].get("rawTAF") or ""
            out["taf_raw"] = raw
            import re
            gusts = [int(g) for g in re.findall(r"G(\d+)KT", raw)]
            if gusts:
                out["taf_gust_mph"] = round(max(gusts) * 1.15078)
    except Exception:
        pass
    return out


def fetch_iem(station="DAY"):
    """Iowa State IEM — an independent (university) mesonet mirror of the
    ASOS feed. Used as a cross-check on the NWS observation: if the two
    disagree materially, something is wrong with one of them."""
    try:
        d = fetch_json("https://mesonet.agron.iastate.edu/api/1/currents.json"
                       f"?network=OH_ASOS&station={station}",
                       timeout=20, cache_ttl=300)
        rows = d.get("data") or []
        if rows:
            r = rows[0]
            return {"station": station, "temp_f": r.get("tmpf"),
                    "wind_mph": r.get("sknt") * 1.15078 if r.get("sknt") else None,
                    "gust_mph": r.get("gust") * 1.15078 if r.get("gust") else None,
                    "local_valid": r.get("local_valid")}
    except Exception:
        pass
    return None


def fetch_nwps(usgs_site):
    """NOAA NWPS — the National Weather Service's own river forecast for
    the gauge (USGS gives the observation; NWPS gives the prediction,
    including the forecast crest)."""
    if not usgs_site:
        return None
    try:
        d = fetch_json("https://api.water.noaa.gov/nwps/v1/gauges/"
                       f"{usgs_site}/stageflow", timeout=25, cache_ttl=900)
        fc = (d.get("forecast") or {}).get("data") or []
        if not fc:
            return {"forecast_crest_ft": None}
        peak = max(fc, key=lambda x: x.get("primary") or -1)
        return {"forecast_crest_ft": peak.get("primary"),
                "forecast_crest_time": peak.get("validTime"),
                "status": (d.get("status") or {}).get("current") if isinstance(d.get("status"), dict) else None}
    except Exception:
        return None


def fetch_afd(office="ILN"):
    """The local NWS office's Area Forecast Discussion — the human
    forecasters' own reasoning, straight from NWS Wilmington."""
    try:
        d = fetch_json(f"https://api.weather.gov/products/types/AFD/locations/{office}",
                       timeout=20, cache_ttl=900)
        graph = d.get("@graph") or []
        if not graph:
            return None
        latest = graph[0]
        prod = fetch_json(f"https://api.weather.gov/products/{latest['id']}",
                          timeout=20, cache_ttl=900)
        text = prod.get("productText") or ""
        excerpt = ""
        for marker in (".DISCUSSION...", ".SYNOPSIS...", ".KEY MESSAGES..."):
            i = text.find(marker)
            if i >= 0:
                excerpt = " ".join(text[i + len(marker):i + len(marker) + 600].split())
                break
        if not excerpt and text:
            excerpt = " ".join(text.split()[:80])
        return {"office": office, "issued": latest.get("issuanceTime"),
                "excerpt": excerpt[:600]}
    except Exception:
        return None


def fetch_nws(cfg):
    """NWS layer: nearest-station observation (ground truth), gridpoint gust
    voters, active alert count, and the county FIPS for the FEMA lookup.
    Display/context only — warnings remain the NWS's own products."""
    out = {"obs": None, "gust_by_date": {}, "pot40_by_date": {},
           "alerts": [], "county_fips": None, "state": None}
    base = "https://api.weather.gov"
    pt = fetch_json(f"{base}/points/{cfg['lat']},{cfg['lon']}", timeout=20,
                    cache_ttl=86400)
    props = pt["properties"]
    county_url = props.get("county") or ""
    if "/county/" in county_url:
        code = county_url.rsplit("/", 1)[-1]  # e.g. OHC113
        out["state"] = code[:2]
        out["county_fips"] = code[3:]
    try:
        stations = fetch_json(props["observationStations"], timeout=20,
                              cache_ttl=86400)
        sid = stations["features"][0]["properties"]["stationIdentifier"]
        obs = fetch_json(f"{base}/stations/{sid}/observations/latest",
                         timeout=20, cache_ttl=300)["properties"]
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
            timeout=25, cache_ttl=1800)["properties"]
        gusts = _series_by_date(grid.get("windGust", {}).get("values"), cfg["tz"])
        out["gust_by_date"] = {d: max(v) * 0.621371 for d, v in gusts.items()}
        pot = _series_by_date(
            grid.get("potentialOf40mphWindGusts", {}).get("values"), cfg["tz"])
        out["pot40_by_date"] = {d: max(v) for d, v in pot.items()}
    except Exception:
        pass
    try:
        alerts = fetch_json(
            f"{base}/alerts/active?point={cfg['lat']},{cfg['lon']}", timeout=20,
            cache_ttl=120)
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
    _throttle()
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
    data = fetch_json(iv_url, timeout=25, cache_ttl=300)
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
    data = fetch_json(url, timeout=25, cache_ttl=86400)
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
                "temp_max": -999.0, "temp_min": 999.0, "hours": 0,
                "snow": 0.0, "rh_min": None, "dew_max": None,
                "vis_min_m": None, "fzra_hours": 0, "fog_hours": 0})
            def _v(name):
                s = h.get(name)
                return s[i] if s and i < len(s) else None
            g = _v("wind_gusts_10m")
            p = _v("precipitation")
            c = _v("cape")
            tp = _v("temperature_2m")
            sn = _v("snowfall")
            rh = _v("relative_humidity_2m")
            dw = _v("dew_point_2m")
            vs = _v("visibility")
            if g is not None:
                row["gust_max"] = g if row["gust_max"] is None else max(row["gust_max"], g)
            if p is not None:
                row["precip"] += p
            if c is not None:
                row["cape_max"] = max(row["cape_max"], c)
            if tp is not None:
                row["temp_max"] = max(row["temp_max"], tp)
                row["temp_min"] = min(row["temp_min"], tp)
            if sn is not None:
                row["snow"] += sn
            if rh is not None:
                row["rh_min"] = rh if row["rh_min"] is None else min(row["rh_min"], rh)
            if dw is not None:
                row["dew_max"] = dw if row["dew_max"] is None else max(row["dew_max"], dw)
            if vs is not None:
                row["vis_min_m"] = vs if row["vis_min_m"] is None else min(row["vis_min_m"], vs)
                if vs < 1000:
                    row["fog_hours"] += 1
            # freezing-rain inference: liquid precip, no snow, near freezing
            if (p is not None and p >= 0.01 and (sn is None or sn <= 0.01)
                    and tp is not None and 30.0 <= tp <= 34.0):
                row["fzra_hours"] += 1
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
    for m, r in models.items():
        if r["snow"] >= 6.0:
            flags.append(f"snow: {r['snow']:.1f} in on {m} (major)")
        elif r["snow"] >= 2.0:
            flags.append(f"snow: {r['snow']:.1f} in on {m}")
        if r["fzra_hours"] >= 2:
            flags.append(f"possible freezing rain / ice mix: {r['fzra_hours']} h "
                         f"of liquid precip at 30-34F on {m}")
        if r["fog_hours"] >= 2:
            flags.append(f"fog: visibility under 0.6 mi for {r['fog_hours']} h on {m}")
        if (r["rh_min"] is not None and r["rh_min"] <= 25
                and (r["gust_max"] or 0) >= 25):
            flags.append(f"fire weather: humidity to {r['rh_min']:.0f}% with "
                         f"gusts {r['gust_max']:.0f} mph on {m}")
        if r["temp_min"] <= 15.0:
            flags.append(f"hard freeze: low {r['temp_min']:.0f}F on {m} "
                         f"(pipes / duck pond)")
        if r["dew_max"] is not None and r["dew_max"] >= 72:
            flags.append(f"oppressive humidity: dewpoint to {r['dew_max']:.0f}F on {m}")
    return flags



# ---------------------------------------------------------------------------
# Visual snaps — radar / satellite / official forecast graphics, saved to
# disk so vision-capable agents can actually look at the weather.
# ---------------------------------------------------------------------------

SNAPS_DIR = os.environ.get(
    "FOREWARN_SNAPS_DIR",
    os.path.join(os.path.expanduser("~"), ".cache", "forewarn", "snaps"))

SNAP_KINDS = {
    "kiln_radar": {
        "label": "NEXRAD KILN (Wilmington OH) base reflectivity — the radar "
                 "that covers home",
        "url": "https://radar.weather.gov/ridge/standard/KILN_0.gif",
        "ext": "gif"},
    "regional_radar": {
        "label": "NWS Central Great Lakes radar composite",
        "url": "https://radar.weather.gov/ridge/standard/CENTGRLAKES_0.gif",
        "ext": "gif"},
    "conus_radar": {
        "label": "NWS national radar composite (CONUS)",
        "url": "https://radar.weather.gov/ridge/standard/CONUS-LARGE_0.gif",
        "ext": "gif"},
    "goes_geocolor": {
        "label": "GOES-19 GeoColor satellite, eastern US sector",
        "url": None,  # resolved from the NESDIS CDN listing
        "ext": "jpg"},
    "spc_day1_outlook": {
        "label": "SPC Day 1 convective outlook map",
        "url": "https://www.spc.noaa.gov/products/outlook/day1otlk.png",
        "ext": "png"},
    "wpc_qpf": {
        "label": "WPC Day 1-2 precipitation forecast (QPF) map",
        "url": "https://www.wpc.ncep.noaa.gov/qpf/fill_94qwbg.gif",
        "ext": "gif"},
    "wpc_forecast_map": {
        "label": "WPC national Day 1 forecast map (fronts + pressure)",
        "url": "https://www.wpc.ncep.noaa.gov/noaa/noaad1.gif",
        "ext": "gif"},
}

_MAGIC = (b"GIF8", b"\xff\xd8\xff", b"\x89PNG")


def _goes_latest_url():
    base = "https://cdn.star.nesdis.noaa.gov/GOES19/ABI/SECTOR/eus/GEOCOLOR/"
    try:  # NESDIS keeps a fixed latest.jpg alias on some sectors
        _throttle()
        req = urllib.request.Request(base + "latest.jpg", headers=UA)
        with urllib.request.urlopen(req, timeout=10) as r:
            if r.read(3) == b"\xff\xd8\xff":
                return base + "latest.jpg"
    except Exception:
        pass
    req = urllib.request.Request(base, headers=UA)
    _throttle()
    with urllib.request.urlopen(req, timeout=25) as r:
        html = r.read().decode("utf-8", "replace")
    import re
    names = re.findall(r"(\d{11}_GOES19-ABI-eus-GEOCOLOR-1000x1000\.jpg)", html)
    if not names:
        raise RuntimeError("no GOES frames in CDN listing")
    return base + max(names)


def fetch_snaps(kinds=None, max_age_s=600):
    """Download (or reuse fresh copies of) the visual snaps. Returns a
    manifest: kind -> {label, path, url, fetched_at, bytes}. Failures are
    recorded per-kind, never fatal."""
    os.makedirs(SNAPS_DIR, exist_ok=True)
    manifest_path = os.path.join(SNAPS_DIR, "manifest.json")
    manifest = {}
    try:
        with open(manifest_path) as f:
            manifest = json.load(f)
    except (OSError, ValueError):
        manifest = {}
    wanted = kinds or list(SNAP_KINDS)
    for kind in wanted:
        spec = SNAP_KINDS.get(kind)
        if not spec:
            continue
        cur = manifest.get(kind)
        if cur and cur.get("path") and os.path.exists(cur["path"]):
            age = _time.time() - os.path.getmtime(cur["path"])
            if age < max_age_s:
                cur["age_s"] = int(age)
                continue
        try:
            url = spec["url"] or _goes_latest_url()
            _throttle()
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=30) as r:
                data = r.read()
            if len(data) < 8192 or not data.startswith(_MAGIC):
                raise RuntimeError(f"bad image payload ({len(data)} B)")
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M")
            path = os.path.join(SNAPS_DIR, f"{kind}-{stamp}.{spec['ext']}")
            with open(path, "wb") as f:
                f.write(data)
            manifest[kind] = {"label": spec["label"], "path": path,
                              "url": url, "bytes": len(data),
                              "fetched_at": datetime.now(
                                  timezone.utc).isoformat(timespec="seconds"),
                              "age_s": 0}
        except Exception as e:
            manifest[kind] = {"label": spec["label"], "error": str(e)[:120]}
    try:
        with open(manifest_path, "w") as f:
            json.dump(manifest, f, indent=2)
    except OSError:
        pass
    return {k: manifest[k] for k in wanted if k in manifest}


def build_report(cfg, days=10):
    """Build the full Forewarn report dict for a config + horizon.
    Shared by the CLI and the MCP server. Raises RuntimeError when every
    model fetch fails."""
    models_wanted = ["ecmwf_aifs025_single", "ecmwf_ifs025",
                     "gfs_seamless", "ncep_hrrr_conus"]
    hours_by_model, errors = {}, {}
    for m in models_wanted:
        try:
            h = fetch_model(cfg, m, min(days, 3) if m == "ncep_hrrr_conus" else days)
            if h.get("time"):
                hours_by_model[m] = h
            else:
                errors[m] = "empty response"
        except Exception as e:  # one model down must not sink the run
            errors[m] = str(e)[:120]
    if not hours_by_model:
        raise RuntimeError("all model fetches failed: "
                           + "; ".join(f"{m}: {e}" for m, e in errors.items()))

    spc = {}
    for day in (1, 2, 3):
        if day <= days:
            spc[day] = spc_risk_for_point(cfg, day)

    # Public-source context layers. Each is independent: a failure in one
    # never sinks the run.
    nws, usgs, fema, air, space = None, None, None, None, None
    aviation = iem = nwps = afd = None
    try:
        nws = fetch_nws(cfg)
    except Exception:
        nws = None
    station = "KDAY"
    if nws and nws.get("obs") and nws["obs"].get("station"):
        station = nws["obs"]["station"]
    try:
        aviation = fetch_aviation(station)
    except Exception:
        aviation = None
    try:
        iem = fetch_iem(station[1:] if station.startswith("K") else station)
    except Exception:
        iem = None
    try:
        afd = fetch_afd("ILN")
    except Exception:
        afd = None
    try:
        air = fetch_air(cfg)
    except Exception:
        air = None
    try:
        space = fetch_space()
    except Exception:
        space = None
    try:
        usgs = fetch_usgs(cfg)
    except Exception:
        usgs = None
    if usgs and usgs.get("site"):
        try:
            nwps = fetch_nwps(usgs["site"])
        except Exception:
            nwps = None
    if nws and nws.get("state"):
        try:
            fema = fetch_fema(nws["state"], nws.get("county_fips"))
        except Exception:
            fema = None

    try:
        pathing = fetch_pathing(cfg)
    except Exception:
        pathing = None
    try:
        upstream = fetch_upstream()
    except Exception:
        upstream = None

    try:
        ensembles = fetch_ensembles(cfg, days)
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
        if ens.get("p_snow6", 0) >= 0.2:
            flags.append(f"ensemble: {ens['p_snow6']:.0%} of members drop "
                         f">= 6 in of snow")
        elif ens.get("p_snow2", 0) >= 0.3:
            flags.append(f"ensemble: {ens['p_snow2']:.0%} of members drop "
                         f">= 2 in of snow")
        pf = pfalls.get(date, 0.0)
        if pf >= 8:
            flags.append(f"pressure falling fast: {pf:.0f} hPa in 6 h "
                         f"(deepening system)")
        if i == 0 and aviation and aviation.get("taf_gust_mph"):
            if aviation["taf_gust_mph"] >= 40:
                flags.append(f"KDAY TAF (NOAA aviation) carries gusts to "
                             f"{aviation['taf_gust_mph']} mph today")
        if i == 0 and upstream:
            tor = [a for a in upstream["alerts"]
                   if a["event"] == "Tornado Warning"]
            if tor:
                states = sorted({a["area"].split(",")[0][-2:] if a["area"] else ""
                                 for a in tor})
                flags.append(f"live upstream: {len(tor)} tornado warning(s) "
                             f"in progress ({'; '.join(a['area'][:60] for a in tor[:2])})")
        score, label = risk_score(rollup[date], spc_label, ens, pf)
        out_days.append({"date": date, "models": rollup[date],
                         "spc": spc_label, "flags": flags,
                         "ensemble": ens, "pressure_fall_6h_hpa": round(pf, 1),
                         "risk_score": score, "risk_label": label})

    return {
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "point": {"name": cfg["name"], "lat": cfg["lat"], "lon": cfg["lon"],
                  "tz": cfg["tz"]},
        "context": {"nws": nws, "usgs": usgs, "fema": fema,
                    "air": air, "space": space, "aviation": aviation,
                    "iem": iem, "nwps": nwps, "afd": afd},
        "sources": {
            "open-meteo models (ECMWF AIFS + IFS, NOAA GFS + HRRR)": "ok",
            "open-meteo ensembles (IFS ENS, AIFS ENS, GEFS)":
                "ok" if ensembles else "failed",
            "NWS api.weather.gov (obs/gridpoint/alerts)":
                "ok" if nws else "failed",
            "NOAA aviationweather.gov (METAR/TAF)":
                "ok" if aviation and aviation.get("metar") else "failed",
            "IEM mesonet ASOS cross-check": "ok" if iem else "failed",
            "USGS Water Services (gauge)": "ok" if usgs else "failed",
            "NOAA NWPS (river forecast)": "ok" if nwps else "failed",
            "NWS Wilmington AFD (human discussion)": "ok" if afd else "failed",
            "SPC outlooks + storm reports": "ok",
            "OpenFEMA declarations": "ok" if fema else "failed",
            "CAMS air quality": "ok" if air else "failed",
            "NOAA SWPC space weather": "ok" if space else "failed",
        },
        "pathing": pathing,
        "upstream": upstream,
        "models_ok": sorted(hours_by_model),
        "models_failed": errors,
        "days": out_days,
    }


def format_report(result, days=10):
    """The human-readable summary (what the CLI prints)."""
    cfg_name = result["point"]["name"]
    lat, lon = result["point"]["lat"], result["point"]["lon"]
    nws = result["context"].get("nws")
    usgs = result["context"].get("usgs")
    fema = result["context"].get("fema")
    errors = result.get("models_failed") or {}
    out_days = result["days"]
    lines = []
    lines.append(f"FOREWARN — {cfg_name} ({lat}, {lon}) — next {days} days")
    lines.append(f"models: {', '.join(result['models_ok'])}"
                 + (f"  | failed: {', '.join(errors)}" if errors else ""))
    lines.append("alerts/warnings: NWS only — this is a forecast layer.")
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
        lines.append("  " + " | ".join(bits))
    if nws and nws.get("alerts"):
        lines.append(f"  NWS alerts active for this point: "
                     f"{', '.join(nws['alerts'])}")
    if usgs:
        bits = [f"river gauge {usgs['name']} (USGS {usgs['site']})"]
        if usgs.get("gage_ft") is not None:
            bits.append(f"gage {usgs['gage_ft']} ft")
        if usgs.get("flow_cfs") is not None:
            bits.append(f"flow {usgs['flow_cfs']} cfs")
        if usgs.get("trend"):
            bits.append(usgs["trend"])
        lines.append("  " + " | ".join(bits))
    nwps = result["context"].get("nwps")
    if nwps and nwps.get("forecast_crest_ft") is not None:
        ct = (nwps.get("forecast_crest_time") or "")[:16].replace("T", " ")
        lines.append(f"  NWPS river forecast: crest ~{nwps['forecast_crest_ft']} ft "
                     f"around {ct} UTC")
    aviation = result["context"].get("aviation")
    if aviation and aviation.get("metar"):
        m = aviation["metar"]
        lines.append(f"  {aviation['station']} METAR (NOAA aviation): "
                     f"{m.get('raw')}")
        if aviation.get("taf_gust_mph"):
            lines.append(f"  {aviation['station']} TAF gust call: to "
                         f"{aviation['taf_gust_mph']} mph")
    afd = result["context"].get("afd")
    if afd and afd.get("excerpt"):
        lines.append(f"  NWS Wilmington AFD {afd.get('issued', '')[:16]}: "
                     f"{afd['excerpt'][:280]}")
    if fema and fema.get("latest"):
        l = fema["latest"]
        lines.append(f"  FEMA history for this county: latest declaration "
                     f"{l['date']} — {l['type']} ({l['title']})")
    air = result["context"].get("air")
    if air and air.get("us_aqi") is not None:
        lines.append(f"  air quality: US AQI {air['us_aqi']:.0f} "
                     f"(PM2.5 {air.get('pm2_5')})")
    space = result["context"].get("space")
    if space and space.get("kp") is not None:
        kp = float(space["kp"])
        note = " — geomagnetic storm (G1+)" if kp >= 5 else ""
        lines.append(f"  space weather: Kp {kp:.2f}{note}")
    upstream = result.get("upstream")
    if upstream and (upstream.get("alerts") or upstream.get("reports")):
        lines.append("  live upstream (IL/IN/KY/OH):")
        for a in upstream["alerts"][:6]:
            lines.append(f"    - {a['event']}: {a['area'][:70]}")
        reps = upstream["reports"]
        if reps:
            tor = [r for r in reps if "TOR" in (r["type"] or "").upper()]
            lines.append(f"    - SPC storm reports today in-region: "
                         f"{len(reps)} ({len(tor)} tornado)")
            for r in reps[-3:]:
                lines.append(f"      {r['time']} {r['type']} {r['magnitude']} "
                             f"{r['location']}, {r['county']} {r['state']}")
    pathing = result.get("pathing")
    if pathing and pathing.get("points"):
        lines.append("  storm pathing (GFS onsets, next 24 h):")
        for p in pathing["points"]:
            onset = p["onset"][11:16] if p["onset"] else "--:--"
            pg = f"{p['peak_gust']:.0f} mph" if p["peak_gust"] else "n/a"
            lines.append(f"    - {p['name']:<18} {p['dist_mi']:>4} mi  "
                         f"rain onset {onset}  peak gust {pg}")
        mo = pathing.get("motion")
        if mo:
            lines.append(f"    motion estimate: from {mo['from']} toward "
                         f"{mo['toward']} at ~{mo['speed_mph']} mph — home "
                         f"gets ~{mo['lead_hours']} h lead")
    lines.append("")
    flagged = [d for d in out_days if d["flags"]]
    if flagged:
        peak = max(out_days, key=lambda d: d["risk_score"])
        lines.append(f"outlook: first flagged day {flagged[0]['date']} — "
                     f"peak risk {peak['date']} ({peak['risk_label']}, "
                     f"{peak['risk_score']}/100)")
        lines.append("")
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
        snows = [r["snow"] for r in d["models"].values()]
        if snows and max(snows) >= 0.05:
            line += f"  snow {min(snows):.1f}-{max(snows):.1f} in"
        ens = d.get("ensemble") or {}
        probs = []
        if "p_gust58" in ens:
            probs.append(f"P(gust58) {ens['p_gust58']:.0%}")
        if "p_gust40" in ens:
            probs.append(f"P(gust40) {ens['p_gust40']:.0%}")
        if "p_rain1" in ens:
            probs.append(f"P(rain1in) {ens['p_rain1']:.0%}")
        if "p_snow2" in ens:
            probs.append(f"P(snow2in) {ens['p_snow2']:.0%}")
        if probs:
            line += "  | ens " + " ".join(probs)
        if d["spc"]:
            line += f"  SPC {d['spc']}"
        if nws and d["date"] in (nws.get("gust_by_date") or {}):
            line += f"  | NWS gusts to {nws['gust_by_date'][d['date']]:.0f} mph"
            pot = (nws.get("pot40_by_date") or {}).get(d["date"])
            if pot is not None:
                line += f" (40+ mph potential {pot:.0f}%)"
        lines.append(line)
        for f in d["flags"]:
            any_flags = True
            lines.append(f"    ! {f}")
    if not any_flags:
        lines.append("")
        lines.append("no risk flags in the horizon — models agree it's quiet.")
    else:
        lines.append("")
        lines.append("forewarned is forearmed: flags above are days-ahead "
                     "signals, not warnings.")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="Forewarn — AI-vs-physics house forecast")
    ap.add_argument("--days", type=int, default=10)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--hours", action="store_true")
    ap.add_argument("--snaps", action="store_true",
                    help="download radar/satellite/forecast-graphic snaps "
                         "and print their paths")
    args = ap.parse_args()

    if args.snaps:
        man = fetch_snaps()
        for kind, info in man.items():
            if "error" in info:
                print(f"{kind}: FAILED — {info['error']}")
            else:
                print(f"{kind}: {info['path']} ({info['bytes']} B) — "
                      f"{info['label']}\n  source: {info['url']}")
        return 0

    cfg = load_config()
    try:
        result = build_report(cfg, args.days)
    except RuntimeError as e:
        print(f"forewarn: {e}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, indent=2))
        return 0

    print(format_report(result, args.days))
    if args.hours:
        print("\nhourly detail available in --json output (hourly series per model).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
