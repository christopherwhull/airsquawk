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

**Live Anomaly & Change Feed.** Diff-based operational events stored in a dedicated 500-event ring
buffer (latest 150 returned by the API) so frequent altitude changes cannot crowd out higher-signal
anomalies:
- **Diversions** (`critical`): arrival airport changed for an existing GUFI.
- **Reroutes** (`high`): filed route string changed, shown with an inline `- old` / `+ new` diff.
- **Cancellations** (`medium`): status transitioned to `CANCELLED` or `DROPPED`.
- **Emergency squawks** (`critical`): beacon codes `7500` (hijack), `7600` (NORDO/radio), or `7700`
  (emergency).

Includes type filter buttons (**All**, **Diversions**, **Reroutes**, **Cancelled**), a search box
(callsign, airports, center, operator, or summary), a **Pause / Resume** toggle, and clickable
callsigns that open AirSquawk's Flight Plan Lookup page (by 6-hex address when present, otherwise
by callsign query).

**Altitude Changes (≥ 4,000 ft).** A separate full-width scrollable table with sticky headers,
backed by its own 500-event ring buffer (latest 150 returned by the API). Shows time, clickable
callsign, aircraft type, `DEP → ARR` pair, controlling center, `From` / `To` flight levels
(`FLxxx`), and color-coded signed change (`↑ +… ft` climb in green, `↓ -… ft` descent in amber).
Includes **All / Climb ↑ / Descent ↓** filters, a search input, and a live count badge.

**Airport Surges (Last 5 min) & ARTCC Activity Surges (Last 5 min).** Compares each airport's or
center's activity over the last 5 minutes against its 30-minute rolling baseline, displaying recent
count, reroutes, cancellations or filings, and a surge ratio pill (highlighted when `≥ 2.0x`).

**Busiest Arrival Airports & Top Operators (Live).** Top live inbound arrival counts and operator
counts across `ACTIVE` and `PROPOSED` flight plans.

## Screenshots

![FDPS Live Surge & Anomaly Radar overview](guide/img/fdps-trends.png)

Live overview showing KPI totals, the anomaly and reroute diff feed (with SID/STAR and airway
amendments), 5-minute airport surges, and ARTCC activity surges.

![Altitude Changes table](guide/img/fdps-trends-altitude.png)

The dedicated **Altitude Changes (≥ 4,000 ft)** table keeps climb and descent reassignments separate
from the anomaly feed, with direction filters, search, flight levels, and signed foot deltas.

## API Endpoint

- `GET http://localhost:8766/api/trends` — returns JSON containing:
  - `airsquawkUrl`: configured base URL for Flight Plan Lookup links
  - `startedAt`, `generatedAt`, `snapshotCount`
  - `totals`: cumulative event counts by type (`diversion`, `reroute`, `cancellation`, `altitude`,
    `squawk`)
  - `stats`: current snapshot totals, status breakdown, `topArrivals`, `topDepartures`,
    `topCentres`, `topOperators`, and `amendmentRatePct`
  - `airportSurges`, `centreSurges`: ranked 5-minute vs. 30-minute surge rows
  - `events`: latest anomaly events (up to 150; excludes altitude changes)
  - `altitudeEvents`: latest altitude reassignment events ≥ 4,000 ft (up to 150; includes `deltaAlt`)
  - `timeline`: rolling snapshot summary series (last 60 entries)

## Notes & Limits

- Diff-based events (diversions, reroutes, cancellations, and altitude changes) begin after the
  second snapshot is read; the first snapshot establishes the baseline. Emergency squawks are
  checked immediately on the first load as well.
- All event history and surge baselines are kept in memory and reset when `fdps_trends.py` restarts.
- The page polls `/api/trends` every 4 seconds; the backend checks `runtime/fdps-flightplans.json`
  for modification-time changes every 3 seconds.
