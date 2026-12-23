# Forewarn

**Be forewarned, not just informed.**

A house-point weather forecaster that runs the new AI weather models
*against* the classic physics models for one configured location, compares
them hour by hour, and flags risk days **days ahead** — while there's still
time to prepare.

Most weather apps answer "what's it doing now?" Forewarn answers
"what's coming, how much do the models agree about it, and when should I
start paying attention?"

## What it does

- Pulls **ECMWF AIFS** — the operational AI weather model — for your point.
- Pulls **NOAA GFS** and **HRRR** (the physics models) for the same point.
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
python3 forewarn.py                  # 7-day summary with risk flags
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

## Known data limits

Open-Meteo's AIFS feed carries temperature, precipitation, mean wind and
pressure — but no gusts and no CAPE. So gust and instability comparisons run
on GFS/HRRR, while AIFS still votes on rain totals, temperatures and mean
wind, and joins the rain-disagreement check. Direct ECMWF AIFS GRIB (which
carries more fields) is a planned upgrade path.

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
