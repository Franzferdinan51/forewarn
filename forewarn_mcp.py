#!/usr/bin/env python3
"""
Forewarn MCP server — lets other agents (Hermes, LM Studio clients,
grok-local, any MCP host) call Forewarn as tools.

Transport: stdio, newline-delimited JSON-RPC 2.0 (the MCP stdio protocol).
Zero dependencies: Python stdlib only, same as forewarn.py.

Tools:
  forewarn_outlook   {days?}            -> the full text summary
  forewarn_day       {date?, days?}     -> one day's full detail (JSON)
  forewarn_risk_days {min_score?, days?}-> only the days that need watching
  forewarn_now       {}                 -> ground truth + river + alerts (fast)

Reports are cached on disk for 20 minutes (shared across server
processes), so a room full of agents doesn't hammer the data sources.

Config comes from forewarn.py's own config (config.json next to it, or
FOREWARN_LAT / FOREWARN_LON / FOREWARN_TZ).
"""

import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import forewarn as fw  # noqa: E402

CACHE_DIR = os.path.join(os.path.expanduser("~"), ".cache", "forewarn-mcp")
CACHE_TTL = 20 * 60  # seconds
SERVER = {"name": "forewarn", "version": "1.9.0"}

TOOLS = [
    {
        "name": "forewarn_outlook",
        "description": (
            "Full Forewarn outlook for the configured home point: AI model "
            "(ECMWF AIFS) vs physics models (ECMWF IFS, GFS, HRRR), 132-member "
            "ensemble probabilities, per-day risk scores and flags, SPC "
            "outlook, NWS ground truth, USGS river gauge, FEMA county "
            "history. Use for 'what's the weather doing this week', storm "
            "prep, and any days-ahead risk question. Alerts/warnings remain "
            "NWS products; this is a forecast layer."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "minimum": 1, "maximum": 16,
                         "default": 10,
                         "description": "Forecast horizon in days"},
            },
        },
    },
    {
        "name": "forewarn_day",
        "description": (
            "Full structured detail for one date in the horizon: per-model "
            "numbers, risk score/label, ensemble probabilities, SPC label, "
            "pressure fall, and every flag. Defaults to today."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string",
                         "description": "YYYY-MM-DD; defaults to today"},
                "days": {"type": "integer", "minimum": 1, "maximum": 16,
                         "default": 10},
            },
        },
    },
    {
        "name": "forewarn_risk_days",
        "description": (
            "Only the days at or above a risk score — the 'what do I need "
            "to watch' view. Returns date, score, label and flags per day."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "min_score": {"type": "integer", "minimum": 0, "maximum": 100,
                              "default": 15},
                "days": {"type": "integer", "minimum": 1, "maximum": 16,
                         "default": 10},
            },
        },
    },
    {
        "name": "forewarn_pathing",
        "description": (
            "Storm pathing: live NWS warnings in progress in the upstream "
            "states (IL/IN/KY/OH), SPC storm reports so far today, model "
            "rain-onset times for a ring of surrounding cities "
            "(Evansville, Indianapolis, Louisville, Lexington, Cincinnati, "
            "Fort Wayne, Columbus), and a rough motion estimate with the "
            "lead time that buys home. Use when storms are approaching or "
            "to judge whether upstream activity is tracking this way."),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "forewarn_snaps",
        "description": (
            "Download the visual snaps — NEXRAD radar (KILN + regional + "
            "national composites), GOES-19 GeoColor satellite, SPC Day 1 "
            "outlook map, WPC rain-forecast and national forecast maps — "
            "and return each image's local file path (on the MCP host) "
            "plus its source URL, so a vision-capable agent can open and "
            "read the actual imagery. Snaps refresh at most every 10 "
            "minutes. Optionally pass kinds to fetch a subset."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "kinds": {"type": "array", "items": {"type": "string"},
                          "description": "Subset of: kiln_radar, "
                                         "regional_radar, conus_radar, "
                                         "goes_geocolor, spc_day1_outlook, "
                                         "wpc_qpf, wpc_forecast_map"},
            },
        },
    },
    {
        "name": "forewarn_now",
        "description": (
            "Fast context only, no model run: nearest-station observation, "
            "active NWS alerts for the point, nearest USGS river gauge with "
            "12 h trend, and the county's latest FEMA declaration."),
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def _read_cache(path):
    try:
        if time.time() - os.path.getmtime(path) < CACHE_TTL:
            with open(path) as f:
                return json.load(f)
    except (OSError, ValueError):
        pass
    return None


def get_report(days):
    """Disk-cached build_report, shared across server processes, with a
    single-flight build lock: if ten agents ask at once, one builds and
    the rest read the cache — the data sources see one report's worth of
    requests, not ten."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = os.path.join(CACHE_DIR, f"report-{days}.json")
    cached = _read_cache(path)
    if cached is not None:
        return cached
    import fcntl
    with open(os.path.join(CACHE_DIR, "build.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        cached = _read_cache(path)  # another process may have just built it
        if cached is not None:
            return cached
        cfg = fw.load_config()
        report = fw.build_report(cfg, days)
        try:
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(report, f)
            os.replace(tmp, path)
        except OSError:
            pass
        return report


def tool_outlook(args):
    days = int(args.get("days", 10))
    report = get_report(days)
    return fw.format_report(report, days)


def tool_day(args):
    days = int(args.get("days", 10))
    report = get_report(days)
    date = args.get("date")
    if not date:
        date = report["days"][0]["date"] if report["days"] else None
    for d in report["days"]:
        if d["date"] == date:
            return json.dumps({"date": d["date"], "risk_score": d["risk_score"],
                               "risk_label": d["risk_label"], "spc": d["spc"],
                               "flags": d["flags"], "ensemble": d["ensemble"],
                               "pressure_fall_6h_hpa": d["pressure_fall_6h_hpa"],
                               "models": d["models"]}, indent=2)
    return f"no forecast day {date} in the {days}-day horizon"


def tool_risk_days(args):
    days = int(args.get("days", 10))
    min_score = int(args.get("min_score", 15))
    report = get_report(days)
    picked = [{"date": d["date"], "risk_score": d["risk_score"],
               "risk_label": d["risk_label"], "flags": d["flags"]}
              for d in report["days"] if d["risk_score"] >= min_score]
    if not picked:
        return f"no days at or above risk {min_score} in the next {days} days"
    lines = [f"{p['date']}  [{p['risk_label']} {p['risk_score']}]"
             + "".join(f"\n    ! {f}" for f in p["flags"]) for p in picked]
    return "\n".join(lines)


def tool_now(args):
    cfg = fw.load_config()
    nws = usgs = fema = aviation = iem = nwps = afd = None
    try:
        nws = fw.fetch_nws(cfg)
    except Exception:
        pass
    try:
        usgs = fw.fetch_usgs(cfg)
    except Exception:
        pass
    if nws and nws.get("state"):
        try:
            fema = fw.fetch_fema(nws["state"], nws.get("county_fips"))
        except Exception:
            pass
    station = "KDAY"
    if nws and nws.get("obs") and nws["obs"].get("station"):
        station = nws["obs"]["station"]
    for fn, kw in ((fw.fetch_aviation, {"station": station}),
                   (fw.fetch_iem, {"station": station[1:] if station.startswith("K") else station}),
                   (fw.fetch_afd, {})):
        try:
            r = fn(**kw)
            if fn is fw.fetch_aviation:
                aviation = r
            elif fn is fw.fetch_iem:
                iem = r
            else:
                afd = r
        except Exception:
            pass
    if usgs and usgs.get("site"):
        try:
            nwps = fw.fetch_nwps(usgs["site"])
        except Exception:
            pass
    return json.dumps({"nws": nws, "usgs": usgs, "fema": fema,
                       "aviation": aviation, "iem": iem, "nwps": nwps,
                       "afd": afd}, indent=2)


def tool_pathing(args):
    report = get_report(3)
    out = []
    upstream = report.get("upstream") or {}
    if upstream.get("alerts"):
        out.append("live upstream warnings/watches (IL/IN/KY/OH):")
        for a in upstream["alerts"][:10]:
            out.append(f"  - {a['event']}: {a['area'][:80]}")
    reps = upstream.get("reports") or []
    if reps:
        out.append(f"SPC storm reports today in-region: {len(reps)}")
        for r in reps[-5:]:
            out.append(f"  {r['time']} {r['type']} {r['magnitude']} "
                       f"{r['location']}, {r['county']} {r['state']} — "
                       f"{r['comments']}")
    pathing = report.get("pathing") or {}
    if pathing.get("points"):
        out.append("storm pathing (GFS onsets, next 24 h):")
        for p in pathing["points"]:
            onset = p["onset"][11:16] if p["onset"] else "--:--"
            pg = f"{p['peak_gust']:.0f} mph" if p["peak_gust"] else "n/a"
            out.append(f"  - {p['name']:<18} {p['dist_mi']:>4} mi  "
                       f"rain onset {onset}  peak gust {pg}")
        mo = pathing.get("motion")
        if mo:
            out.append(f"motion estimate: from {mo['from']} toward "
                       f"{mo['toward']} at ~{mo['speed_mph']} mph — home "
                       f"gets ~{mo['lead_hours']} h lead")
    return "\n".join(out) if out else "no pathing data available"


def tool_snaps(args):
    kinds = args.get("kinds") or None
    man = fw.fetch_snaps(kinds)
    lines = []
    for kind, info in man.items():
        if "error" in info:
            lines.append(f"{kind}: FAILED — {info['error']}")
        else:
            lines.append(f"{kind} — {info['label']}\n"
                         f"  file: {info['path']} ({info['bytes']} B, "
                         f"fetched {info['fetched_at']})\n"
                         f"  source: {info['url']}")
    return "\n".join(lines) if lines else "no snaps available"


HANDLERS = {
    "forewarn_outlook": tool_outlook,
    "forewarn_day": tool_day,
    "forewarn_risk_days": tool_risk_days,
    "forewarn_now": tool_now,
    "forewarn_pathing": tool_pathing,
    "forewarn_snaps": tool_snaps,
}


def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def handle(msg):
    method = msg.get("method", "")
    mid = msg.get("id")
    if method == "initialize":
        proto = (msg.get("params") or {}).get("protocolVersion", "2024-11-05")
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": proto,
            "capabilities": {"tools": {}},
            "serverInfo": SERVER,
        }})
    elif method.startswith("notifications/"):
        pass  # notifications need no reply
    elif method == "ping":
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}})
    elif method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name", "")
        args = params.get("arguments") or {}
        fn = HANDLERS.get(name)
        if fn is None:
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": f"unknown tool: {name}"}],
                "isError": True}})
            return
        try:
            text = fn(args)
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text", "text": text}]}})
        except Exception as e:
            log(f"tool {name} failed: {e}")
            send({"jsonrpc": "2.0", "id": mid, "result": {
                "content": [{"type": "text",
                             "text": f"forewarn error: {e}"}],
                "isError": True}})
    elif mid is not None:
        send({"jsonrpc": "2.0", "id": mid, "error": {
            "code": -32601, "message": f"method not found: {method}"}})


def main():
    log(f"forewarn MCP server {SERVER['version']} ready (stdio)")
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        try:
            handle(msg)
        except Exception as e:  # never let one bad message kill the server
            log(f"handler error: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
