# API Summary

This page documents the most commonly used server API endpoints and their basic request/response shapes. Use these examples when calling endpoints directly, writing tests, or asking the AI to modify behavior.

## Key endpoints

- `GET /api/heatmap-data?hours=<n>`
  - Returns a 1nm grid heatmap for the requested past `<n>` hours.
  - Response: `{ grid: [ { lat_min, lat_max, lon_min, lon_max, count }, ... ] }`.

- `GET /api/positions?hours=<n>`
  - Returns recent aircraft positions. The UI uses this for live markers; prefer small `hours` for live UX.

- `GET /api/position-timeseries-live?minutes=<n>&resolution=<m>`
  - Returns time-bucketed position counts and per-bucket aircraft lists for recent minutes.

- `GET /api/track?hex=<hex>&minutes=<n>`
  - Returns recent track points for an aircraft hex (short-tail drawing).
  - Response: `{ track: [ { lat, lon, alt, timestamp }, ... ] }`.

- `GET /api/flights` and `POST /api/flights/batch`
  - `GET /api/flights` lists flights; fields may include `aircraft_model`, `manufacturer`, and `bodyType` when available.
  - `POST /api/flights/batch` accepts `{ icao24: [...] }` and returns a lightweight batch of flight/enriched data (used to avoid many per-marker calls in the UI).

- `POST /api/aircraft/batch` and `GET /api/aircraft/:icao24`
  - Batch and per-aircraft metadata endpoints for registration, model, and other lookup fields.

- `GET /api/squawk-transitions`
  - Aggregated squawk transition data; returned records are enriched when type data is available.

- `GET /api/airlines`, `GET /api/aircraft-types`, `GET /api/airline-database`
  - Return reference lists used by the UI and enrichment flows.

- `GET /api/v1logos/:airlineCode` and `GET /api/v2logos/:airlineCode`
  - Logo image endpoints used by the UI (calls return image content or 404).

- `GET /api/health`, `GET /api/server-status`, `GET /api/cache-status`
  - Health and runtime status endpoints; useful for automated checks and headless captures.

- `POST /api/restart`
  - Controlled restart endpoint for CI/ops. Requires `RESTART_API_TOKEN` environment variable to be set on the server.

## Enrichment fields (when present)

Many endpoints return enriched aircraft fields when the types database or the OpenSky aircraft DB contains that information. Common fields:

- `manufacturer` — e.g. `"Boeing"`
- `bodyType` — e.g. `"Narrow Body"`, `"Regional Jet"`
- `aircraft_model` — e.g. `"Boeing 737-800"`

These appear on flight records, squawk records, and some position-timeseries responses where enrichment is merged.

## Simulator endpoints (port 3002, requires sim running on 8080)

These endpoints proxy or cache data from the piaware simulator. They are used by the Aircraft Tracker (`/tracker`) and are unavailable when the sim is not running.

- `GET /api/aircraft`
  - Returns the full live aircraft list from the simulator.
  - Response: `{ now, aircraft: [ { hex, flight, lat, lon, alt_baro, gs, track, squawk, … }, … ] }`

- `GET /api/aircraft/:hex`
  - Returns a single aircraft by hex code (proxied live from sim).
  - Response: same fields as a single element from `/api/aircraft`.

- `GET /api/flightplan/hex/:hex`
  - Returns the cached flight plan for a hex code. Node caches responses for 60 seconds.
  - Response object fields:
    ```
    hex, flight, type, dep, dst
    dep_lat, dep_lon, dst_lat, dst_lon
    squawk, route
    sid, sid_alt, sid_waypoints: [ { id, lat, lon }, … ]
    star, star_alt, star_waypoints: [ { id, lat, lon }, … ]
    waypoints: [ { id, lat, lon }, … ]   ← enroute only
    dep_time, phase, target_alt
    ac_lat, ac_lon, ac_gs             ← injected by sim from live position
    next_wpt_idx, last_wpt_idx, rwy, clearance, route_block
    ```
  - Returns 404 when no flight plan exists (VFR / unknown hex).

- `GET /api/flightplan/:reg`
  - Looks up a flight plan by registration (proxied live from sim, not cached).

- `GET /api/flightplans`
  - Returns all currently cached flight plans in one response (used by the arrival board).
  - Also triggers a background warm-up pass for visible IFR aircraft not yet cached.
  - Response: `{ now, flightplans: [ … ] }`

- `GET /tile/:layer/:z/:x/:y`
  - Tile proxy; forwards to the tile server on port 3004 and caches tiles for 24 hours.

## API v2 (version 2.0.0)

A separate code path in `lib/api-v2.js` with compact payloads and pushed updates. The v1 endpoints above are unchanged. Every v2 response carries an `X-API-Version: 2.0.0` header. The new heatmap page at `/heatmap-v2` uses only v2.

- `GET /api/v2`
  - Version and a list of the v2 endpoints and socket events.

- `GET /api/v2/live`
  - Snapshot of all live aircraft: `{ v, seq, t, aircraft: [ ac … ] }`.
  - Use this for a one-off read, or as a fallback when the socket is down.

- `GET /api/v2/heatmap?hours=24`
  - Density grid of stored positions in 1 NM cells, the same grid as `/api/heatmap-data`.
  - `hours` is 1 to 744.
  - Response: `{ v, hours, cellDeg, generatedAt, buildMs, total, cellCount, maxCount, cells }`, where `cells` is a flat array `[latIdx, lonIdx, count, …]`. A cell covers `latIdx*cellDeg` to `(latIdx+1)*cellDeg`, and the same for longitude.
  - Results are cached for 60 s per `hours` value and built in chunks, so the server keeps answering other requests while it builds.
  - Responses send an `ETag`. A repeat request inside the cache window gets `304 Not Modified`.

- `GET /api/v2/track/:hex?minutes=60`
  - One aircraft's stored track, plus its latest live position.
  - Response: `{ v, hex, minutes, stride: 4, fields: ["t","lat","lon","alt"], points: [t, lat, lon, alt, …] }`.
  - `minutes` is 1 to 1440. A malformed hex returns 400.

### Socket.io namespace `/v2`

Connect with `io('/v2')`.

| Event | Direction | Payload |
|---|---|---|
| `snapshot` | server → client | `{ v, seq, t, aircraft: [ ac … ] }`. Sent on connect and after a `resync`. |
| `delta` | server → client | `{ v, seq, t, upd: [ … ], del: [ hex … ] }`. Sent on every server poll tick. |
| `resync` | client → server | No payload. Asks for a fresh `snapshot`. |

- Each `upd` entry is `{ h, …only the fields that changed }`. A newly seen aircraft arrives as a full record. Merge each entry into the record you hold.
- `del` lists aircraft that are no longer tracked.
- `seq` goes up by one each tick. If a delta's `seq` is not your last one plus 1, you missed a frame: send `resync`.
- An empty delta is still sent each tick and works as a heartbeat.
- The server encodes each delta once for all clients, and skips it entirely when no `/v2` client is connected.

Aircraft record fields:

| Key | Meaning |
|---|---|
| `h` | ICAO hex |
| `f` | callsign |
| `la`, `lo` | latitude and longitude, 5 decimal places |
| `a` | altitude in ft, or `"ground"` |
| `g` | ground speed in kt |
| `t` | track in degrees |
| `vr` | vertical rate in fpm |
| `s` | squawk |
| `ty` | type code |
| `r` | registration |
| `al` | airline |
| `c` | ADS-B category |
| `ts` | last seen, in ms (in deltas, take it from the frame's `t`) |

Measured with 500 aircraft, all moving: a delta is about 28 KB, against about 88 KB when full records are sent.

Example:

```bash
curl -i "http://localhost:3002/api/v2/heatmap?hours=4" | head -n 12
```

## FDPS Live Surge & Anomaly Radar (port 8766)

Standalone Python service (`tools/fdps_trends.py`, `npm run fdps:trends`, port configurable via `FDPS_TRENDS_PORT`, default `8766`). Diffs `runtime/fdps-flightplans.json` across snapshots and enriches airport, ARTCC/center, airline, and fix metadata from local reference files when present. See [FDPS_Trends.md](FDPS_Trends.md).

- `GET http://localhost:8766/api/trends` (`Cache-Control: no-store`)
  - Returns: `airsquawkUrl`, `startedAt`, `generatedAt`, `snapshotCount`, `totals`, `stats` (`total`, `statuses`, `amendmentRatePct`, `routedFlights`, `mostCommonFix`, `topFixes`, `cancellationsByAirline`, `topDepartures`, `topArrivals`, `topOperators`, `topCentres`), `airportSurges`, `centreSurges`, `events` (latest 150 non-altitude anomalies with enriched names), `altitudeEvents` (latest 150 altitude changes ≥ 4,000 ft with `deltaAlt`), and `timeline` (last 60 snapshots).

```bash
curl "http://localhost:8766/api/trends" | jq '{snapshotCount, totals, mostCommonFix: .stats.mostCommonFix, topCanc: .stats.cancellationsByAirline[:3]}'
```

## Notes for developers

- Prefer the batch endpoints (`/api/flights/batch`, `/api/aircraft/batch`) for UI enrichment to avoid S3 scans or per-marker requests.
- Use `/api/track` and `positionCache` for short-tail drawing in the client; the endpoint is optimized to read from in-memory cache rather than heavy S3 operations.
- Waypoint arrays in `/api/flightplan/*` are **objects** `{ id, lat, lon }`, not `[lat, lon]` pairs. When rendering on a Leaflet map, extract `w.lat` / `w.lon` explicitly.
- When adding/changing endpoints, update `lib/api-routes.js`, then update this page and `docs/AI_HELPER.md` so the AI assistant and the wiki stay in sync.

Example: curl the track API for a hex `a0a644` over the last 15 minutes:

```bash
curl "http://localhost:3002/api/track?hex=a0a644&minutes=15" | jq
```

Example: curl the flight plan for hex `aa4a90`:

```bash
curl "http://localhost:3002/api/flightplan/hex/aa4a90" | jq '{dep,dst,sid,star,wpts:.waypoints|length}'
```

See also: `Cache_Status`, `Heatmap`, and `Positions` wiki pages for more operational tips.

