# FDPS Live Surge & Anomaly Radar

A standalone local web dashboard that watches `runtime/fdps-flightplans.json` (updated roughly every
15 seconds by `tools/fdps-relay.js`), diffs every flight plan's GUFI across snapshots, and surfaces
live FAA NAS anomalies, altitude reassignments, and airport/ARTCC activity surges.

It runs as its own lightweight Python HTTP server (port `8766`) and links callsigns directly into
AirSquawk's Flight Plan Lookup page.

## Running it

1. Start the FAA SWIM FDPS relay so `runtime/fdps-flightplans.json` is being updated:
   - With the full stack: `python tools/start-all.py --no-sim` (with `FDPS_ENABLED=true` and `FDPS_*`
     credentials in `.env`), or
   - Standalone relay: `npm run fdps:relay`
2. Start the trends server:
   ```
   npm run fdps:trends
   ```
   (equivalent to `python -X utf8 tools/fdps_trends.py`)
3. Open http://localhost:8766.

### Requirements

- Python 3 standard library only (no extra `pip` packages required).
- Read access to `runtime/fdps-flightplans.json`.
- Optional local enrichment files (gracefully skipped if missing):
  - `tools/world-airports.csv` and `tools/airport-names.json` (airport names & locations)
  - `airline_database.json` (ICAO operator → airline names)
  - `runtime/nas-navdb.json` (FAA CIFP fix types & coordinates, plus airway/SID/STAR/airport sets)

### Settings

| Environment variable | Default | Meaning |
|---|---|---|
| `FDPS_TRENDS_PORT` | `8766` | Port for the web UI and `/api/trends` |
| `AIRSQUAWK_URL` | `http://localhost:3002` | Base URL for clickable callsign links to `/flightplan-lookup.html` |

## What the page shows

**KPI bar.** Live totals across the current session and latest snapshot:
- **Active Flights** and **Tracked GUFIs**
- **Diversions**, **Reroutes**, **Cancellations**, and **Alt Changes**
- **Amended %** (share of flight plans carrying an `AH` amendment message or `planSource: "AH"`)
- **Top Fix** (most common named fix/navaid across routed `ACTIVE`/`PROPOSED` flight plans, with
  flight count, fix type, and hover tooltip showing share % and primary center)

**Live Anomaly & Change Feed.** Diff-based operational events stored in a dedicated 500-event ring
buffer (latest 150 returned by the API) so frequent altitude changes cannot crowd out higher-signal
anomalies:
- **Diversions** (`critical`): arrival airport changed for an existing GUFI.
- **Reroutes** (`high`): filed route string changed, shown with an inline `- old` / `+ new` diff.
- **Cancellations** (`medium`): status transitioned to `CANCELLED` or `DROPPED`.
- **Emergency squawks** (`critical`): beacon codes `7500` (hijack), `7600` (NORDO/radio), or `7700`
  (emergency).

Center tags display enriched ARTCC/facility names (e.g., `ZLA · Los Angeles Center`), summary lines
include human-readable airport names (`· San Diego Intl → Hartsfield Jackson Atlanta Intl`), and
the search box matches callsigns, airport/center codes, enriched names, operators, and summaries.
Includes type filter buttons (**All**, **Diversions**, **Reroutes**, **Cancelled**), a
**Pause / Resume** toggle, and clickable callsigns that open AirSquawk's Flight Plan Lookup page
(by 6-hex address when present, otherwise by callsign query).

**Most Common Flight Plan Fixes (Live).** Ranks the top 15 named fixes, VORs, NDBs, en-route, and
terminal waypoints across `ACTIVE` and `PROPOSED` flight plans (filtering out airports, airways,
SIDs/STARs, fix-radial-distance tokens, and raw coordinates). Enriched with `runtime/nas-navdb.json`
for type badges (`VOR`, `NDB`, `Enroute`, `Terminal`), latitude/longitude coordinates, flight count,
share %, and primary controlling center (code + enriched name).

**Cancellations by Airline.** Per-airline `CANCELLED` and `DROPPED` counts across all tracked
GUFIs, session transition counts (`Sess`), cancel+drop rate %, and enriched airline names from
`airline_database.json` (with ICAO prefix fallback from `^([A-Z]{3})\d` callsigns). Includes an
**All / Cancel Only** toggle and highlights rate pills at `≥ 15%` (with `≥ 3` combined).

**Altitude Changes (≥ 4,000 ft).** A separate full-width scrollable table with sticky headers,
backed by its own 500-event ring buffer (latest 150 returned by the API). Shows time, clickable
callsign, aircraft type, `DEP → ARR` pair with enriched airport names underneath, controlling center
with enriched center name underneath, `From` / `To` flight levels (`FLxxx`), and color-coded signed
change (`↑ +… ft` climb in green, `↓ -… ft` descent in amber). Includes **All / Climb ↑ /
Descent ↓** filters, a search input matching codes and enriched names, and a live count badge.

**Airport Surges (Last 5 min) & ARTCC Activity Surges (Last 5 min).** Compares each airport's or
center's activity over the last 5 minutes against its 30-minute rolling baseline, displaying
enriched airport/center names (with full location tooltips on airports), recent count, reroutes,
cancellations or filings, and a surge ratio pill (highlighted when `≥ 2.0x`).

**Aligned Live Rankings Row.** Four side-by-side single-column cards directly below the main
feed/sidebar grid (top 10 rows each, all enriched with full names and hover tooltips):
- **Busiest Departure Airports (Live)** (`Outbound`)
- **Busiest Arrival Airports (Live)** (`Inbound`)
- **Top Operators (Live)** (`Flights`)
- **Busiest Centers (Live)** (`Flights`)

## Screenshots

![FDPS Live Surge & Anomaly Radar overview](guide/img/fdps-trends.png)

Live overview showing the 8-KPI bar (including **Top Fix: `JHW`, 42 flights · VOR**), the anomaly
and reroute diff feed with enriched center and airport names, and 5-minute **Airport Surges** with
enriched airport names.

![Most Common Flight Plan Fixes, ARTCC Activity Surges, and Cancellations by Airline](guide/img/fdps-trends-fixes-cancellations.png)

**Most Common Flight Plan Fixes (Live)** across 1,675 routed plans (`JHW`, `LEV`, `IRK`, `PONCT`,
`RUSSA`, `WLKES`), enriched **ARTCC Activity Surges**, and **Cancellations by Airline** (`UAL`,
`AAL`, `VOI`, `JBU`, `DAL`) with airline names and cancel/drop rates.

![Aligned single-column Departure, Arrival, Operator, and Center rankings](guide/img/fdps-trends-rankings.png)

The aligned 4-card single-column rankings row: **Busiest Departure Airports**, **Busiest Arrival
Airports**, **Top Operators**, and **Busiest Centers** — all enriched with full names.

![Altitude Changes table](guide/img/fdps-trends-altitude.png)

The dedicated **Altitude Changes (≥ 4,000 ft)** table with enriched airport route names, center
names, direction filters, search, flight levels, and signed foot deltas.

## API Endpoint

- `GET http://localhost:8766/api/trends` — returns JSON containing:
  - `airsquawkUrl`: configured base URL for Flight Plan Lookup links
  - `startedAt`, `generatedAt`, `snapshotCount`
  - `totals`: cumulative event counts by type (`diversion`, `reroute`, `cancellation`, `altitude`,
    `squawk`)
  - `stats`: current snapshot totals, status breakdown, `topArrivals`, `topDepartures`,
    `topCentres` (all with enriched `name`; airports also include `fullName`), `topOperators` (with
    airline `name`), `amendmentRatePct`, `routedFlights`, `mostCommonFix`, `topFixes` (top 15 with
    `kind`, `lat`, `lon`, `count`, `pct`, `centre`, `centreName`), and `cancellationsByAirline` (top
    25 with `code`, `name`, `cancelled`, `dropped`, `combined`, `sessionCancelled`, `sessionDropped`,
    `sessionTotal`, `totalFlights`, `cancelRatePct`)
  - `airportSurges`, `centreSurges`: ranked 5-minute vs. 30-minute surge rows with enriched `name`
    (and `fullName` on airports)
  - `events`: latest anomaly events (up to 150; excludes altitude changes; includes `depName`,
    `arrName`, `centreName`, plus `oldArrName`/`newArrName` on diversions)
  - `altitudeEvents`: latest altitude reassignment events ≥ 4,000 ft (up to 150; includes `deltaAlt`,
    `depName`, `arrName`, and `centreName`)
  - `timeline`: rolling snapshot summary series (last 60 entries)

## Notes & Limits

- Diff-based events (diversions, reroutes, cancellations, and altitude changes) begin after the
  second snapshot is read; the first snapshot establishes the baseline. Emergency squawks are
  checked immediately on the first load as well.
- All event history and surge baselines are kept in memory and reset when `fdps_trends.py` restarts.
- The page polls `/api/trends` every 4 seconds; the backend checks `runtime/fdps-flightplans.json`
  for modification-time changes every 3 seconds.
