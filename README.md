# Forewarn

**Be forewarned, not just informed.**

A house-point weather forecaster that runs the new AI weather models
*against* the classic physics models for one configured location, compares
them hour by hour, and flags risk days **days ahead** — while there's still
time to prepare.

Most weather apps answer "what's it doing now?" Forewarn answers
"what's coming, how much do the models agree about it, and when should I
start paying attention?"

## Predictive, not just current

Forewarn is built to look ahead:

- **Ensembles, not single lines.** 132 ensemble members (ECMWF IFS ENS 51,
  ECMWF AIFS ENS 51, NOAA GEFS 30) turn every day into probabilities:
  P(gusts ≥ 40 mph), P(gusts ≥ 58 mph), P(rain ≥ 0.5 in), P(rain ≥ 1 in).
  A day where 40% of members cross a damaging threshold gets flagged days
  before any single model commits to it.
- **A risk score per day** (0–100, every point explainable from the listed
  flags) ranks the whole 10-day horizon, with an outlook line naming the
  first flagged day and the peak-risk day.
- **Trends, not snapshots.** Maximum 6-hour pressure fall per day (a
  deepening-system signal) and the river gauge's 12-hour trend — rising,
  falling, or steady — show which way things are moving.

## What it does

- Pulls **ECMWF AIFS** — the operational AI weather model — and **ECMWF
  IFS** (its physics flagship) for your point.
- Pulls **NOAA GFS** and **HRRR** (the US physics models) for the same point.
- Layers in the public record around the models: **NWS** observations,
  gridpoint gust data and active alerts, **SPC** convective outlooks,
  **USGS** river gauges, and **FEMA** disaster-declaration history for
  your county.
- Rolls every model up per day: max gusts, total rain, CAPE (instability),
  temperature extremes.
- Flags a day when any model crosses a risk threshold (damaging gusts,
  heavy rain, high instability, heat, cold) — **or when the models disagree
  with each other**, which is where forecast busts live.
- Overlays the **SPC convective outlook** (Day 1–3) for your point.
- Zero dependencies. Python 3 stdlib only. Data from
  [Open-Meteo](https://open-meteo.com) (free, keyless) and NOAA/SPC.

## What it is not

**Not a warning system.** Alerts and warnings come from the National
Weather Service, full stop. Forewarn is a forecast layer: it tells you a
risky day is forming three days out so the official warnings, when they
come, are never a surprise.

## Quick start

```sh
cp config.example.json config.json   # set your lat/lon/tz (gitignored)
python3 forewarn.py                  # 10-day summary with risk flags
python3 forewarn.py --days 3         # shorter horizon
python3 forewarn.py --json           # machine-readable, for pipelines
```

Config can also come from `FOREWARN_LAT`, `FOREWARN_LON`, `FOREWARN_TZ`
environment variables. The example config points at Dayton, Ohio.

Example output:

```
FOREWARN — Home (39.7589, -84.1916) — next 7 days
models: ecmwf_aifs025_single, gfs_seamless, ncep_hrrr_conus
alerts/warnings: NWS only — this is a forecast layer.

2026-12-23  hi 61F lo 45F  gusts 28-41 mph  rain 0.31-0.52 in  SPC SLGT
    ! instability: CAPE to 1650 J/kg (gfs)
    ! SPC convective outlook: SLGT
2026-12-24  hi 33F lo 27F  gusts 22-30 mph  rain 0.02-0.05 in
...
```

## Data sources

Forewarn is deliberately built only on public, keyless sources — the same
record the professionals use:

| Layer | Source | What it adds |
| --- | --- | --- |
| AI model | ECMWF AIFS via Open-Meteo | The operational AI forecast |
| Physics models | ECMWF IFS, NOAA GFS, NOAA HRRR via Open-Meteo | Independent forecast voters |
| Ground truth | NWS API — nearest ASOS station | What is actually happening at your point, now |
| Gust voters | NWS API — raw gridpoint data | NWS's own gust forecast + % potential of 40+ mph gusts, per day |
| Alerts | NWS API — active alerts for the point | Displayed for context; warnings remain NWS products |
| METAR + TAF | NOAA aviationweather.gov (direct NOAA, independent of the NWS API) | Second observation feed + the airport forecast's own gust calls |
| ASOS cross-check | Iowa State IEM mesonet | Independent mirror of the ASOS feed — disagreement with NWS obs gets surfaced |
| River forecast | NOAA NWPS | The forecast crest for the gauge (USGS gives the observation; NWPS gives the prediction) |
| Forecaster discussion | NWS Wilmington (ILN) Area Forecast Discussion | The local human forecasters' own reasoning |
| Storm reports | SPC climo reports (direct) | Confirmed ground truth from upstream, same day |
| Ensembles | ECMWF IFS ENS + AIFS ENS, NOAA GEFS via Open-Meteo | Per-day exceedance probabilities (gusts 40/58 mph, rain 0.5/1 in) |
| Convective outlook | NOAA Storm Prediction Center | Day 1–3 categorical risk (MRGL/SLGT/ENH/MDT/HIGH) for the point |
| Rivers | USGS Water Services | Nearest live stream gauge: gage height + flow — the flood early-warning layer |
| History | OpenFEMA | Your county's disaster-declaration record: what has actually hurt this county before |

One honest limit: Open-Meteo's AIFS feed carries temperature,
precipitation, mean wind and pressure — but no gusts and no CAPE. So gust
and instability comparisons run on GFS/HRRR/IFS, while AIFS still votes on
rain totals, temperatures and mean wind, and joins the rain-disagreement
check. Reading the raw public model files directly (ECMWF/NOMADS GRIB) is
a planned upgrade path — but note the NWS gridpoint layer already gives
Forewarn an independent, official gust signal for every day in the
horizon.

## All-weather coverage

Not just storms. Every day in the horizon is checked for: severe
convection (SPC + CAPE), damaging wind, heavy rain, **snowfall (with
ensemble probabilities), freezing-rain/ice inference, fog, fire weather
(low humidity + wind), hard freezes, oppressive dewpoints, heat and
cold** — plus air quality (US AQI, PM2.5) and space weather (NOAA Kp
index) in the context lines.

## Storm pathing — surrounding cities + live upstream

Weather arrives from somewhere. Forewarn watches a ring of surrounding
cities (Evansville, Indianapolis, Louisville, Lexington, Cincinnati,
Fort Wayne, Columbus): model rain-onset times per city give home a lead
time and a rough motion estimate ("from Evansville toward NE at
~56 mph — home gets ~4 h lead"). On top of the models, the **live
upstream layer** pulls NWS warnings in progress across IL/IN/KY/OH and
SPC's storm reports for today — if tornado warnings are firing upstream,
today's risk entry says so by name. Exposed as the `forewarn_pathing`
MCP tool and as a section in the outlook.

## Visual snaps — radar & forecast graphics

`forewarn.py --snaps` (or the `forewarn_snaps` MCP tool) downloads the
pictures, not just the numbers — saved locally with a manifest so any
vision-capable agent can open and read them:

- **NEXRAD radar**: KILN (Wilmington OH, home's radar), Central Great
  Lakes composite, national CONUS composite (NWS ridge)
- **GOES-19 GeoColor** satellite, eastern US sector (NOAA NESDIS)
- **SPC Day 1 outlook map**, **WPC rain-forecast (QPF) map**, **WPC
  national forecast map** (fronts/pressure)

Snaps refresh at most every 10 minutes and are validated as real images
before saving. Each manifest entry carries the file path and the source
URL.

## MCP server — let your agents use it

Forewarn ships with an MCP server so other AI agents can call it as
tools: `forewarn_outlook`, `forewarn_day`, `forewarn_risk_days`,
`forewarn_now`, `forewarn_pathing`, `forewarn_snaps`.

**stdio** (local agents):

```sh
python3 forewarn_mcp.py
```

**HTTP** (host it on a server box; Streamable HTTP transport, stateless
JSON form):

```sh
FOREWARN_MCP_BIND=100.x.x.x FOREWARN_MCP_PORT=8795 \
    python3 forewarn_mcp_http.py
# MCP endpoint: http://100.x.x.x:8795/mcp   health: /health
```

Register it in an MCP host config:

```json
{ "mcpServers": { "forewarn": { "url": "http://100.x.x.x:8795/mcp" } } }
```

Reports are cached on disk for 20 minutes, shared across processes, so a
room full of agents doesn't hammer the data sources. There is **no
authentication** — bind it to a private network (tailnet/LAN) only,
never the open internet.

## API etiquette

Every source Forewarn uses is a **free public service**, and Forewarn is
built to stay a rounding error on their traffic:

- **Identified**: every request carries an honest User-Agent naming the
  project (`Forewarn/1.7 (github.com/Franzferdinan51/forewarn; personal,
  non-commercial)`), as the NWS API asks.
- **Throttled**: a global client-side limiter spaces all outbound
  requests (max ~4/second across every source combined) — far below the
  published free-tier ceilings (e.g. Open-Meteo's non-commercial tier:
  10,000 calls/day; a full Forewarn report uses ~20).
- **Backs off**: on HTTP 429/503 it honors `Retry-After` and retries at
  most twice. No retry storms, ever.
- **Caches**: slow-changing layers are disk-cached (NWS point metadata
  and FEMA history for a day, SPC outlooks and gridpoint data 30 min,
  observations and river readings 5 min, alerts 2 min), and the MCP
  server caches whole reports for 20 minutes behind a single-flight
  lock — ten agents asking at once costs the sources one build.
- **Non-commercial**: personal research use, within each source's free
  terms (Open-Meteo, NOAA/NWS, USGS, OpenFEMA, NOAA SWPC, ECMWF open
  data). If you run it commercially, get the appropriate licenses.

## Why AI vs physics, side by side?

Since 2023, AI models trained on decades of reanalysis (GraphCast, GenCast,
Pangu-Weather, ECMWF's AIFS) have matched or beaten the physics models on
most standard measures — and they run in minutes. But each model family
still busts in its own way. Agreement across independent models is the
oldest confidence signal in forecasting; disagreement is the earliest
warning that a day deserves watching. Forewarn just automates that
comparison for the one point on Earth you actually live at.

## License

MIT
