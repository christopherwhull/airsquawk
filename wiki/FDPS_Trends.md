# FDPS Live Surge & Anomaly Radar

The FDPS Live Surge & Anomaly Radar is a standalone local dashboard that watches the FAA SWIM FDPS
flight plan snapshot (`runtime/fdps-flightplans.json`) and highlights live NAS anomalies, altitude
reassignments, and airport/ARTCC activity surges.

## Features

- **KPI Bar**: Live Active Flights, Tracked GUFIs, Diversions, Reroutes, Cancellations, Alt Changes,
  Amended %, and **Top Fix** (#1 most common flight plan fix)
- **Live Anomaly & Change Feed**: Diversions, route amendments/reroutes (with inline old/new route
  diffs), cancellations/drops, and emergency squawks (`7500` / `7600` / `7700`), enriched with
  airport and ARTCC/center names and kept in their own ring buffer so frequent altitude changes
  cannot evict them
- **Most Common Flight Plan Fixes (Live)**: Top 15 named fixes/VORs/NDBs/waypoints across
  active/proposed routes (classified via `runtime/nas-navdb.json`) with type badges, coordinates,
  flight counts, share %, and primary controlling center
- **Cancellations by Airline**: Per-airline `CANCELLED` / `DROPPED` counts, session transition
  counts, cancel+drop rate %, enriched airline names (`airline_database.json`), and **All / Cancel
  Only** toggle
- **Aligned Live Rankings Row**: Single-column side-by-side cards for **Busiest Departure
  Airports**, **Busiest Arrival Airports**, **Top Operators**, and **Busiest Centers** — all
  enriched with full names and hover tooltips
- **Altitude Changes (≥ 4,000 ft) Table**: Dedicated scrollable table with enriched airport route
  and center names, **All / Climb ↑ / Descent ↓** filters, search box, flight-level transitions
  (`FLxxx`), and color-coded foot deltas
- **Airport & ARTCC Surges**: Compares last-5-minute activity against a 30-minute rolling baseline
  (highlighted at `≥ 2.0x`), enriched with airport and center names
- **AirSquawk Links**: Clickable callsigns open Flight Plan Lookup on the main server (by hex when
  available, or by callsign)

## Usage

1. Run the FDPS relay (`python tools/start-all.py --no-sim` with `FDPS_ENABLED=true`, or
   `npm run fdps:relay`)
2. Start the radar server: `npm run fdps:trends` (or `python -X utf8 tools/fdps_trends.py`)
3. Open http://localhost:8766

Requirements: Python 3 standard library only (no extra packages). Optionally reads
`tools/world-airports.csv`, `tools/airport-names.json`, `airline_database.json`, and
`runtime/nas-navdb.json` for name and fix enrichment.

## Screenshots

![FDPS Live Surge & Anomaly Radar overview](../docs/guide/img/fdps-trends.png)

![Most Common Flight Plan Fixes, ARTCC Activity Surges, and Cancellations by Airline](../docs/guide/img/fdps-trends-fixes-cancellations.png)

![Aligned single-column Departure, Arrival, Operator, and Center rankings](../docs/guide/img/fdps-trends-rankings.png)

![Altitude Changes table](../docs/guide/img/fdps-trends-altitude.png)

## API Endpoint

All on `http://localhost:8766`:

- `/api/trends`: Live snapshot stats (`topFixes`, `mostCommonFix`, `routedFlights`,
  `cancellationsByAirline`, `topDepartures`, `topArrivals`, `topOperators`, `topCentres`), KPI
  totals, enriched `airportSurges` and `centreSurges`, anomaly `events`, separate `altitudeEvents`,
  and rolling `timeline`

Full documentation: [FDPS_TRENDS.md](../docs/FDPS_TRENDS.md)
