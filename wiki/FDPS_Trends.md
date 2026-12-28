# FDPS Live Surge & Anomaly Radar

The FDPS Live Surge & Anomaly Radar is a standalone local dashboard that watches the FAA SWIM FDPS
flight plan snapshot (`runtime/fdps-flightplans.json`) and highlights live NAS anomalies, altitude
reassignments, and airport/ARTCC activity surges.

## Features

- **KPI Bar**: Live Active Flights, Tracked GUFIs, Diversions, Reroutes, Cancellations, Alt Changes,
  and Amended %
- **Live Anomaly & Change Feed**: Diversions, route amendments/reroutes (with inline old/new route
  diffs), cancellations/drops, and emergency squawks (`7500` / `7600` / `7700`), kept in their own
  ring buffer so frequent altitude changes cannot evict them
- **Altitude Changes (≥ 4,000 ft) Table**: Dedicated scrollable table with **All / Climb ↑ /
  Descent ↓** filters, search box, flight-level transitions (`FLxxx`), and color-coded foot deltas
- **Airport & ARTCC Surges**: Compares last-5-minute activity against a 30-minute rolling baseline
  (highlighted at `≥ 2.0x`)
- **Busiest Arrivals & Top Operators**: Live counts across active and proposed flight plans
- **AirSquawk Links**: Clickable callsigns open Flight Plan Lookup on the main server (by hex when
  available, or by callsign)

## Usage

1. Run the FDPS relay (`python tools/start-all.py --no-sim` with `FDPS_ENABLED=true`, or
   `npm run fdps:relay`)
2. Start the radar server: `npm run fdps:trends` (or `python -X utf8 tools/fdps_trends.py`)
3. Open http://localhost:8766

Requirements: Python 3 standard library only (no extra packages).

## Screenshots

![FDPS Live Surge & Anomaly Radar overview](../docs/guide/img/fdps-trends.png)

![Altitude Changes table](../docs/guide/img/fdps-trends-altitude.png)

## API Endpoint

All on `http://localhost:8766`:

- `/api/trends`: Live snapshot stats, KPI totals, `airportSurges`, `centreSurges`, anomaly
  `events`, separate `altitudeEvents`, and rolling `timeline`

Full documentation: [FDPS_TRENDS.md](../docs/FDPS_TRENDS.md)
