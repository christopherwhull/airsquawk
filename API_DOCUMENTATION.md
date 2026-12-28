# AirSquawk API Documentation

## Overview

The AirSquawk provides a comprehensive REST API for accessing live and historical flight data, aircraft information, and system status. All endpoints return JSON responses unless otherwise noted.

## Base URL
```
http://localhost:3002/api/
```

## Authentication
Most endpoints do not require authentication. The `/api/restart` endpoint supports optional token-based authentication.

## Self-documenting routes

The server lists its own routes, so this page does not have to be the only source of truth:

- `GET /api` returns every route with its description: summary, path and query parameters, example request body, example response and error codes. Filters: `?tag=simulator`, `?q=<text>` (path or summary), `?undocumented=1`. It also reports `shadowed`: routes that can never run because an earlier route matches the same path.
- `GET /api/openapi.json` returns the same as an OpenAPI 3 document, for Swagger UI, Postman or client generators.

Descriptions live next to each route, as an object between the path and the handler (see `lib/route-docs.js` for the fields):

```js
app.get('/api/sim/runways/:icao', {
    summary: 'Runway status at a simulator airport',
    tags: ['simulator'],
    params: { icao: 'airport ICAO, e.g. KORD' },
    responses: { 404: 'No runway data for that airport' },
}, handler);
```

`__tests__/route-docs.test.js` fails if a route is shadowed, if a simulator, flight-plan or API v2 route loses its description, or if the number of undescribed routes goes up. New routes need a description. When you describe an existing one, lower `MAX_UNDOCUMENTED` in that test.

---

## Core Data Endpoints

### GET `/api/positions`
Returns live aircraft positions within a specified time window.

**Parameters:**
- `hours` (number, optional): Hours to look back (default: 24)

**Response:**
```json
{
  "aircraftCount": 42,
  "positions": [
    {
      "hex": "A1B2C3",
      "lat": 40.7128,
      "lon": -74.0060,
      "altitude": 35000,
      "speed": 500,
      "heading": 90,
      "squawk": "1234",
      "timestamp": 1700000000000,
      "manufacturer": "Boeing",
      "aircraft_model": "737-800",
      "operator": "American Airlines"
    }
  ]
}
```

---

### GET `/api/heatmap-data`
Returns aircraft position density aggregated into a 1 nautical mile grid.

**Parameters:**
- `hours` (number, optional): Hours to look back (default: 24)

**Response:**
```json
{
  "grid": [
    {
      "lat_min": 40.0,
      "lat_max": 40.0167,
      "lon_min": -74.0,
      "lon_max": -73.9833,
      "count": 15
    }
  ]
}
```

---

### GET `/api/aircraft/:icao24`
Returns detailed information for a specific aircraft.

The same path first serves live simulator state: when the simulator has that aircraft, you get its `aircraft.json` record. When it doesn't, or the simulator isn't running, the request falls through to this aircraft-database lookup.

**Parameters:**
- `icao24` (string, required): Aircraft ICAO24 identifier

**Response:**
```json
{
  "hex": "A1B2C3",
  "registration": "N123AA",
  "manufacturer": "Boeing",
  "model": "737-800",
  "typecode": "B738",
  "operator": "American Airlines",
  "owner": "American Airlines Inc",
  "built": "2015-01-01",
  "engines": "CFM56-7B",
  "category": "Large Jet"
}
```

---

### POST `/api/aircraft/batch`
Returns enriched aircraft information for multiple aircraft in a single request.

**Request Body:**
```json
{
  "hexes": ["A1B2C3", "B2C3D4", "C3D4E5"]
}
```

**Response:**
```json
{
  "A1B2C3": {
    "registration": "N123AA",
    "manufacturer": "Boeing",
    "model": "737-800",
    "operator": "American Airlines"
  }
}
```

---

### GET `/api/airlines`
Returns the complete airline database with IATA/ICAO codes and names.

**Response:**
```json
{
  "AAL": {
    "name": "American Airlines",
    "logo": "/api/v2logos/AAL"
  },
  "DAL": {
    "name": "Delta Air Lines",
    "logo": "/api/v2logos/DAL"
  }
}
```

---

### GET `/api/v2logos/:code`
Serves airline or manufacturer logos.

**Parameters:**
- `code` (string, required): Airline code (e.g., "AAL") or manufacturer name

**Response:** PNG/SVG image file

---

## Flight Tracking Endpoints

### GET `/api/flight`
Returns flight information for a specific aircraft.

**Parameters:**
- `icao` (string, required): Aircraft ICAO24 identifier

**Response:**
```json
{
  "hex": "A1B2C3",
  "callsign": "AAL123",
  "origin": "KJFK",
  "destination": "KLAX",
  "altitude": 35000,
  "speed": 500,
  "heading": 270,
  "distance_to_destination": 2450
}
```

---

### GET `/api/flights`
Returns flight data with optional filtering.

**Parameters:**
- `limit` (number, optional): Maximum number of flights to return
- `hours` (number, optional): Hours to look back
- `airline` (string, optional): Filter by airline code

**Response:**
```json
{
  "flights": [
    {
      "hex": "A1B2C3",
      "callsign": "AAL123",
      "origin": "KJFK",
      "destination": "KLAX",
      "departure_time": 1700000000000,
      "arrival_time": 1700010000000
    }
  ]
}
```

---

### POST `/api/flights/batch`
Returns flight information for multiple aircraft.

**Request Body:**
```json
{
  "hexes": ["A1B2C3", "B2C3D4"]
}
```

**Response:** Similar to `/api/flights` but for specified aircraft.

### GET `/api/track`
Returns historical track points for an aircraft with vertical rate information for flight phase coloring.

**Parameters:**
- `hex` (string, required): Aircraft hex identifier
- `minutes` (number, optional): Minutes to look back (default: 15)

**Response:**
```json
{
  "track": [
    {
      "lat": 40.7128,
      "lon": -74.0060,
      "alt": 35000,
      "timestamp": 1700000000000,
      "vertical_rate": 1200
    }
  ]
}
```

**Fields:**
- `vertical_rate`: Vertical speed in feet per minute (positive = climbing, negative = descending)
- Used by frontend for color-coded track segments: red (descending), green (climbing), yellow (level)

---

## Analytics Endpoints

### GET `/api/airline-stats`
Returns statistics grouped by airline.

**Parameters:**
- `hours` (number, optional): Hours to look back (default: 24)

**Response:**
```json
{
  "AAL": {
    "flights": 25,
    "positions": 1250,
    "avg_altitude": 32000,
    "max_range": 2800
  }
}
```

---

### GET `/api/squawk`
Returns the most recent squawk code seen for one aircraft. The heatmap popup uses it when a position record has no squawk.

**Parameters:**
- `hex` (string, required): ICAO24 address of the aircraft

**Response:**
```json
{ "squawk": "4215" }
```
`squawk` is `null` if no code has been seen. Returns `400` if `hex` is missing.

### GET `/api/squawk-transitions`
Returns squawk code transition data.

**Parameters:**
- `hours` (number, optional): Hours to look back (default: 0.1667, approximately 10 minutes)
- `startTime` (number, optional): Start timestamp in milliseconds
- `endTime` (number, optional): End timestamp in milliseconds

**Response:**
```json
{
  "transitions": [
    {
      "hex": "A1B2C3",
      "from": "1200",
      "to": "1234",
      "timestamp": 1700000000000,
      "altitude": 15000
    }
  ]
}
```

With `dataSource.provider` `fdps` the answer holds live transitions only: the code changes the
server has seen since it started, never stored history (which comes from earlier sources, the
simulator or a receiver). The response then adds `"source": "live"` and `liveSince` (when this
server process started, ms; transitions are not kept across restarts), and the squawk page says so.
In the other modes live transitions are merged with stored history from that same moment. An FDPS code changes only when ATC reassigns it in a flight plan
message (AH, FH, HU or RE); position reports carry no code.

---

### GET `/api/reception-range`
Returns reception range analysis by bearing and altitude.

**Parameters:**
- `hours` (number, optional): Hours to look back (default: 24)
- `startTime` (number, optional): Custom range start in Unix milliseconds
- `endTime` (number, optional): Custom range end in Unix milliseconds

When supplied, `startTime` and `endTime` must be provided together.

**Response:**
```json
{
  "sectors": {
    "0_5000": {
      "bearing": 0,
      "altBand": 5000,
      "maxRange": 250.4,
      "count": 45
    }
  },
  "maxRange": 250.4,
  "positionCount": 120,
  "uniqueAircraft": 18,
  "startTime": 1765573200000,
  "endTime": 1765659600000,
  "earliestPosition": 1765576800000,
  "latestPosition": 1765659000000,
  "receiverLat": 41.8,
  "receiverLon": -87.8
}
```

---

## System Status Endpoints

### GET `/api/health`
Returns system health status.

**Response:**
```json
{
  "status": "healthy",
  "timestamp": 1700000000000,
  "uptime": 3600,
  "version": "1.0.0"
}
```

---

### GET `/api/cache-status`
Returns current server cache, reference database, logo, S3 operation and processing
status. The `/cache` page combines this endpoint with `/api/heatmap-stats` for heatmap
coverage details.

**Response:**
```json
{
  "positionCache": {
    "totalPositions": 1250,
    "uniqueAircraft": 45,
    "uniqueFlights": 38,
    "uniqueAirlines": 12,
    "lastRefresh": "2026-12-12T18:00:00.000Z",
    "cacheMemoryMb": 2.4
  },
  "aircraftDatabase": {
    "loaded": true,
    "aircraftCount": 516721,
    "source": "opensky_aircraft_cache.json",
    "downloaded": "2026-12-08T22:59:49.569Z"
  },
  "typeDatabase": {
    "loaded": true,
    "typeCount": 296,
    "created": "2025-11-30T23:40:32.727Z",
    "version": "1.0"
  },
  "apiCache": {
    "historicalStats": 4,
    "squawkTransitions": 2,
    "airlineStats": 3
  },
  "logoCache": {
    "cachedLogos": 10,
    "totalRequests": 20,
    "cacheHits": 15,
    "cacheMisses": 5
  },
  "logoCoverage": {
    "airlinesWithLogos": 100,
    "totalAirlines": 120,
    "cargoWithLogos": 8,
    "totalCargo": 10,
    "manufacturersWithLogos": 20,
    "totalManufacturers": 25,
    "logosInS3": 145
  },
  "s3Operations": {
    "reads": 120,
    "writes": 80,
    "errors": 0,
    "lastRead": "2026-12-12T18:00:00.000Z",
    "lastWrite": "2026-12-12T17:59:30.000Z"
  },
  "lastProcessing": {
    "flights": "2026-12-12T18:00:00.000Z",
    "airlines": "Never",
    "squawks": "2026-12-12T17:59:00.000Z",
    "heatmap": "2026-12-12T17:58:00.000Z",
    "positions": "2026-12-12T17:57:00.000Z",
    "hourlyRollup": "2026-12-12T17:00:00.000Z"
  }
}
```

---

### GET `/api/server-status`
Returns server performance metrics.

**Response:**
```json
{
  "memory": {
    "used": 150000000,
    "total": 500000000,
    "percentage": 30
  },
  "cpu": {
    "usage": 25.5
  },
  "requests": {
    "total": 15000,
    "perSecond": 2.5
  }
}
```

---

### GET `/api/config`
Returns UI configuration settings.

**Response:**
```json
{
  "mapCenter": [40.7128, -74.0060],
  "defaultZoom": 7,
  "tileServers": ["osm", "carto", "vfr-terminal"],
  "features": {
    "liveTracking": true,
    "heatmap": true,
    "receptionAnalysis": true
  }
}
```

`isSimulator` is true only for the `piaware` provider reading a local feed (the simulator).

### GET `/api/data-source`
The configured live data source, and whether its data is simulated.

**Response:**
```json
{ "provider": "fdps", "simulated": false }
```
`simulated` is true only for the `piaware` provider reading a localhost URL (the simulator).
adsb.lol, FAA FDPS and a real receiver are live traffic. `public/page-nav.js`, loaded by every
page, hides the SIMULATED DATA banner (`#sim-warning` or `[data-sim-warning]`) when it is false.

---

## Administrative Endpoints

### POST `/api/restart`
Triggers a server restart (requires authentication token).

**Headers:**
- `Authorization: Bearer <token>` (optional)
- `X-Restart-Token: <token>` (optional)

**Request Body (alternative):**
```json
{
  "token": "your-restart-token"
}
```

**Response:**
```json
{
  "status": "restarting",
  "message": "Server restart initiated"
}
```

---

## Simulator Control Endpoints

These proxy to the PiAware simulator on port 8080. The rules they control are described
in [docs/SIM_ATC.md](docs/SIM_ATC.md).

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/sim/runways/:icao` | Runway status: open or closed, landing end, approaches set by command, and the STARs under `stars.list` |
| POST | `/api/sim/runways` | Runway, approach or STAR command (see below) |
| GET | `/api/sim/airport/:icao/load` | Arrival load: inbound, holding, demand against capacity, per-runway counts and `gap_60m` |
| GET | `/api/sim/airports` | Simulated airports with their landing runways |
| POST | `/api/sim/flights` | Insert flights: one item, a list, or `{flights:[...]}`. Each item needs `dst` |
| GET | `/api/sim/divert/:hex?dst=ICAO` | Divert choices for an airborne IFR flight: routes, STAR entries and runways with wind alignment |
| POST | `/api/sim/divert/:hex` | Divert an airborne IFR flight (see below) |
| POST | `/api/sim/send-to-fix/:hex` | Insert a named fix before the remaining flight plan and preserve later fixes |
| GET / POST | `/api/sim/spacing` | Landing spacing: `{"seconds": 75}` (30–600) or `{"nm": 3}` (1.5–15) |
| GET / POST | `/api/sim/speeds` | Approach speeds: `ils_max_kt` (140–250), `ils_min_kt` (120–250), `landing_kt` (100–200) |
| POST | `/api/sim/restart` | Save the simulator's state and restart it with the same arguments |
| GET | `/api/airport/:icao` | Airport name (FAA names, plus the Canadian and international airports) |
| GET | `/api/ils` | Active ILS approaches, for drawing |
| GET | `/api/incidents` | Incident log. Filters: `since`, `type`, `airport`, `flight`, `limit` |
| GET | `/api/flightplans?fields=hex,phase,atc` | All flight plans. `fields` trims each one to the keys listed: the full list is about 780 KB, the trimmed one about 66 KB |

`conflict` incidents include the two aircraft, measured horizontal/vertical
separation and the resolution. IFR/IFR lateral resolutions add `fix`, `fix_lat`,
`fix_lon`, `vector_bearing` and `vector_nm`; IFR/VFR resolutions retain the
vertical-climb resolution. The assigned temporary fix is exposed as
`next_fix: { id: "SEPxxxx", kind: "vector", lat, lon, dist_nm }`.

### POST `/api/sim/runways`

**Request Body:**
```json
{ "airport": "KMDW", "runway": "22R", "action": "approach_on", "reason": "optional text" }
```

`action` is one of `close`, `open`, `approach_on`, `approach_off` or `approach_reset`;
`approach_move` with `to` (another arrival runway) re-clears that runway's arrivals to
`to`; `star_open` or `star_close` with `star` (for example `"ESSPO5"`) instead of `runway`.

**Response:** the runway status as returned by the GET, plus:
- `changed`: whether the command changed anything
- `affected`: the callsigns sent around or reassigned

**Errors:** a refused command returns HTTP 400 with `{"error": "..."}`.

### POST `/api/sim/flights`

**Request Body:** one item, a list, or `{"flights": [...]}`:
```json
{ "flights": [
  { "dep": "KORD", "dst": "CYYZ", "count": 3, "min_nm": 90, "max_nm": 120 },
  { "dep": "CYYZ", "dst": "KATL", "phase": "departure" }
] }
```

| Field | Meaning |
|---|---|
| `dst` | Destination ICAO (required) |
| `dep` | Departure ICAO (default: a random airport) |
| `count` | How many flights from this item (default 1) |
| `phase` | `descend` or `cruise`: placed in the air `min_nm`–`max_nm` from `dst` (default 35–120). `departure`: on the ground at `dep`, queued for takeoff under the departure rules |
| `lat`, `lon`, `alt`, `alt_min`, `alt_max`, `gs`, `spread_deg` | Position, altitude and speed for airborne inserts |
| `flight`, `hex`, `squawk` | Optional, only with `count` 1 |

**Response:** `{"inserted": n, "flights": [...], "errors": [{"index", "error"}]}`.
Each flight gives `hex`, `flight`, `dep`, `dst`, `lat`, `lon`, `alt`, `dist_nm` and
`phase`. Departures show `phase: "departure_queue"` plus `sid` and `star`. HTTP 400
if nothing was inserted.

**Airline:** an inserted flight gets an airline that serves both airports in
`tools/airline-networks.json`. For an international flight with no such airline, the
airline serving the international airport is used (Singapore–O'Hare gets Singapore
Airlines). An airborne insert between North America and Dublin, London, Paris or Munich
flies the rest of a North Atlantic Track if one applies.

### GET `/api/sim/divert/:hex?dst=ICAO`

The choices for diverting an airborne IFR flight to `dst`. Without `dst`, only `flight`
is returned. 404 if no airborne IFR flight has that hex.

| Field | Contents |
|---|---|
| `flight` | `hex`, `flight`, `dep`, `dst`, `phase`, `lat`, `lon`, `alt`, `gs`, `track`, `star`, `rwy`, and `divert` if it has been diverted |
| `flight.next_fix` | The live next waypoint fix, with `id`, coordinates and `dist_nm` |
| `flight.flightplan` | The complete current flight-plan block, including route, SID/STAR, waypoint arrays and `route_block` |
| `dst` | `icao`, `lat`, `lon`, `elev`, `wind_from` (degrees), `landing_rwys` (in use now), `dist_nm` (direct) |
| `routes` | `origin`: the filed route from the airport it took off from, joined at its earliest fix within 60° of the way to `dst` that keeps the trip within 8% of the shortest join, so there is no long dogleg (a North Atlantic Track and US airways for international flights). `direct`: from where it is. Each has `available`, `reason` (when not available), `waypoints` and `dist_nm` |
| `stars` | Every STAR: `name`, `open`, `runways`, `generated`, `recommended`, and `entries` (`transition`, entry `fix`, `lat`, `lon`, `dist_nm`, `recommended`). `transition: null` is the common route |
| `runways` | Every runway end: `id`, `crs` (final course), `closed`, `in_use`, `wind_off_deg`, `headwind_pct` (negative = tailwind), `favorable` (within 60° of the wind: landing into it) |
| `recommended` | What the sim would pick: `star`, `transition`, `runway` |

Winds come from the simulator's prevailing-wind model: a direction, no speed.

### POST `/api/sim/divert/:hex`

```json
{ "dst": "KMDW", "route": "origin", "star": "ENDEE8", "transition": "EDENS", "runway": "31L", "reason": "weather at KORD" }
```

| Field | Meaning |
|---|---|
| `dst` | New destination (required) |
| `route` | `origin` (filed route from the departure airport, joined ahead) or `direct` (default) |
| `star`, `transition` | A STAR and its entry. Omit both for the sim's pick |
| `runway` | An ILS runway end. It may be one the airport is not landing on: the flight lands there and is not sequenced with the runways in use. Omit for the runway in use |
| `reason` | Optional, 120 characters |

An aircraft on an approach breaks it off. One far from the new airport climbs back to
cruise (on a North Atlantic Track, at the track level nearest its altitude). The divert
is kept across sim restarts and logged as a `divert` incident.

**Response:** `hex`, `flight`, `from` (old destination), `dst`, `route`, `star`,
`transition`, `runway`, `phase`, `target_alt`, `dist_nm` and `waypoints`. HTTP 400 with
`{"error"}` for an unknown airport, route mode, STAR, transition or runway, or a closed
runway. The page is `/divert` (the tracker's **Divert…** button opens it for the tracked
flight).

### POST `/api/sim/send-to-fix/:hex`

Send an airborne IFR flight directly to a named fix while retaining the rest of the
remaining flight plan.

```json
{ "fix": "JUDDI" }
```

You may provide explicit coordinates instead of a named fix:

```json
{ "fix": "CUSTOM", "lat": 38.75936, "lon": -86.44017 }
```

**Behavior:**
- The fix is inserted immediately before the current remaining waypoint segment.
- Existing later fixes remain in order.
- The aircraft steers toward the supplied fix.
- An unknown named fix is rejected.
- 404 is returned when the hex is not an airborne IFR aircraft.

**Response:** `hex`, `flight`, `fix`, `lat`, `lon`, `dist_nm`, and
`waypoints_retained`.

### Simulator speed

The simulator's `/data/aircraft.json` includes `sim_now` (the sim clock) and
`sim_speed` (the `--speed` it runs at). `now` stays on wall-clock time. See
[docs/SIM_ATC.md](docs/SIM_ATC.md#running-faster).

---

## FAA FDPS Endpoints

Callsigns and flight plans from the FAA SWIM Flight Data Publication Service. `tools/fdps-relay.js`
(started by the server when `FDPS_ENABLED=true`) consumes the FDPS queue, merges every FIXM flight
message per GUFI and writes `runtime/fdps-flightplans.json`. The flight plan routes read that file
and return `503` until it exists.

With `dataSource.provider` set to `fdps` (`npm run configure:data-source -- fdps`), FDPS position
reports within `fdpsRadiusNm` of the receiver position (`0`: the whole feed, about 500 aircraft at
a time), no older than `fdpsMaxAgeSeconds`, are the dashboard's live aircraft: they feed the live
maps, heatmaps, flights and S3 position history. `/api/squawk-transitions` is then live only.
Their `hex` is the ICAO address, or `~` and six GUFI digits when FDPS has not sent one.
`/api/aircraft` then lists the tracked aircraft (`/api/aircraft/:hex` returns one of them, else
the aircraft database entry), and `/api/flightplan/hex/:hex` and
`/api/flightplan/:reg` answer from FDPS in simulator shape (`dep`, `dst`, `route`, `target_alt`,
`phase`, `status` = the FDPS flight status, `source: "fdps"`). Positions refresh every
`FDPS_SNAPSHOT_SECONDS` (default 15).

FDPS sends no flight phase, so `phase` (on the aircraft and the flight plan) is calculated:

| `phase` | When |
|---|---|
| `cancelled`, `landed`, `dropped` | Status CANCELLED, COMPLETED (or an actual arrival time), DROPPED |
| `proposed` | No position yet and status PROPOSED or no actual departure time |
| `approach` | Under 40 nm from the destination, below 10,000 ft, not climbing |
| `climb` / `descend` | Vertical rate above +300 / below −300 fpm |
| `cruise` | Within 1,000 ft of the assigned (else requested) altitude, or level below it |
| `climb` / `descend` | No rate yet and below that altitude: `descend` within 200 nm of the destination, else `climb` |

The vertical rate (`baro_rate` on the aircraft, fpm) comes from successive position reports
(none until two reports, or when they are more than 3 minutes apart); the destination distance
uses the CIFP airport position.

FDPS sends the full route only when a plan is filed (FH), amended (AH) or in HU messages; track
messages add positions. Position reports (TH, HZ) carry no beacon code: an aircraft's `squawk` is
the code ATC last assigned in a flight plan message (AH, FH, HU or RE), not the transponder reply. A flight that was airborne before the relay started has a callsign,
airports and position but no route until it is amended. The relay saves and reloads the snapshot,
so a restart keeps the plans it has.

### Route waypoints (FAA CIFP)

FDPS routes are NAS route text (`KSLC.RUGGD3.PERTY..KAMPR.LONGZ4.KDEN/0058`). To draw them, the
flight plan routes expand them into coordinates with the FAA Coded Instrument Flight Procedures
(CIFP). The CIFP is a manual download: get the current cycle from the
[FAA CIFP page](https://www.faa.gov/air_traffic/flight_info/aeronav/digital_products/cifp/) (the
FAA asks you to accept its Customer Agreement) and save the zip in `tools/` as `CIFP_YYMMDD.zip`.
The server uses the newest cycle in effect (from 0901Z on its date), builds
`runtime/nas-navdb.json` from it (about a second), and checks hourly for a newer cycle, so the next
cycle's zip can go in early. `npm run navdb:build` builds it ahead of time; add
`-- --route "<NAS route>"` to test an expansion. The CIFP and the index stay local.

With the index, `/api/flightplan/hex/:hex` and `/api/flightplan/:reg` (provider `fdps`) add:

| Field | Meaning |
|-------|---------|
| `sid`, `sid_waypoints` | SID name and its fixes, through the transition fix in the route |
| `waypoints` | En route fixes, with airways expanded fix by fix |
| `star`, `star_waypoints` | STAR name and its fixes, from the transition fix in the route |
| `dep_lat`, `dep_lon`, `dst_lat`, `dst_lon` | Airport positions |
| `next_fix`, `next_wpt_idx`, `last_wpt_idx` | The fix ahead of the aircraft's last FDPS position (`kind` `waypoint` or `airport`), and its index into `waypoints` |
| `ac_lat`, `ac_lon`, `ac_gs`, `ac_position_time` | The aircraft's last FDPS position (present without the index too) |
| `route_unresolved` | Route items the CIFP could not place, drawn direct (foreign fixes, airways and airports; procedures not in this cycle) |
| `navdata` | e.g. `"FAA CIFP 2612"` |

Each waypoint is `{ "id": "TERMA", "lat": 42.5, "lon": -85.5 }`. Latitude/longitude points
(`4017N/08512W`) and fix-radial-distance points (`PUB033019`: 19 nm on the PUB 033 radial, using
the navaid's declination) keep the route's text as their `id`. `./.` (route amended from the
present position) is drawn direct. SID and STAR runway transitions are left out because the runway
in use is not in the plan. The CIFP covers the US, so an international route keeps only its US part
and its latitude/longitude points; a foreign fix that shares a US fix's name is dropped when it
lands more than 1000 nm from the route.

### GET `/api/fdps/flights/:identifier`
Flight plans whose callsign, ICAO hex, registration, GUFI or FDPS flight plan id matches,
newest first. Case and spaces are ignored, so the ADS-B hex `a6893e` matches `A6893E`.

**Parameters:**
- `limit` (number, optional): 1-100, default 10

**Response:**
```json
{
  "provider": "faa-fdps",
  "identifier": "DAL8924",
  "generatedAt": "2026-12-13T06:41:05.000Z",
  "count": 1,
  "flights": [{
    "gufi": "2944bf55-fb8c-4024-9e51-7e9f35f02025",
    "callsign": "DAL8924",
    "status": "ACTIVE",
    "departure": "KSLC",
    "arrival": "KDEN",
    "departureTime": { "estimated": "2026-12-13T06:30:00Z", "actual": "2026-12-13T06:33:00Z" },
    "arrivalTime": { "estimated": "2026-12-13T07:28:00Z" },
    "flightRules": "IFR",
    "route": "KSLC.RUGGD3.PERTY..KAMPR.LONGZ4.KDEN/0058",
    "aircraftType": "B752",
    "aircraftAddress": "A6893E",
    "registration": "N649DL",
    "requestedAltitudeFt": 31000,
    "assignedAltitudeFt": 24000,
    "requestedSpeedKt": 463,
    "beaconCode": "2260",
    "position": { "lat": 40.79, "lon": -111.97, "altitudeFt": 12000, "speedKt": 280, "time": "2026-12-13T06:40:55Z" },
    "messageTypes": ["FH", "TH"],
    "updatedAt": "2026-12-13T06:41:02.000Z"
  }]
}
```

Fields appear only when FDPS has sent them. `status` is the FDPS flight status: `PROPOSED`,
`ACTIVE`, `CANCELLED`, `COMPLETED` or `DROPPED`.

### GET `/api/fdps/flightplans`
Current flight plans, newest first.

**Parameters:**
- `dep`, `arr` (string, optional): departure or arrival airport, e.g. `KORD`
- `status` (string, optional): FDPS flight status
- `callsign` (string, optional): callsign prefix, e.g. `UAL`
- `route` (optional): `1` to list only flights whose plan has a route
- `limit` (number, optional): 1-1000, default 100

**Response:** `{ provider, generatedAt, total, matched, count, flights: [...] }`, where `total` is
every flight plan held, `matched` those passing the filters and `count` those returned.

### GET `/api/fdps/positions`
Current FDPS position reports (FAA radar tracks from TH and HZ messages), freshest first. This is a
separate layer: these positions do not enter the live ADS-B/simulator aircraft list, heatmaps or
S3 position history. The relay refreshes the underlying snapshot every 15 s.

**Parameters:**
- `bbox` (optional): `minLat,minLon,maxLat,maxLon`
- `lat`, `lon`, `radiusNm` (optional): radius filter; `radiusNm` defaults to 250
- `maxAge` (seconds, optional): oldest report to include, default 120; `0` for any age
- `limit` (number, optional): 1-20000, default 5000

**Response:**
```json
{
  "provider": "faa-fdps",
  "generatedAt": "2026-12-13T06:41:05.000Z",
  "total": 1,
  "count": 1,
  "positions": [{
    "gufi": "fdda70a4-d565-4f4d-870e-2071a060c42e",
    "callsign": "AAL1729",
    "hex": "a540e3",
    "lat": 33.515278, "lon": -117.274444,
    "altitudeFt": 24700, "speedKt": 462, "trackDeg": 112,
    "time": "2026-12-13T05:59:53Z", "ageSeconds": 12,
    "departure": "KLAX", "arrival": "KMIA", "aircraftType": "A21N", "status": "ACTIVE", "centre": "ZLA"
  }]
}
```

`hex` is the ICAO address in lower case, as ADS-B sources report it, when FDPS has sent one;
`distanceNm` is added with a radius filter. `trackDeg` comes from the FDPS track velocity.

### GET `/api/fdps/track/:identifier`
Recent FDPS position reports for a flight, oldest point first. The identifier is matched like
`/api/fdps/flights/:identifier`. The relay keeps one point per 30 s over the last 60 minutes
(`FDPS_TRACK_SPACING_SECONDS`, `FDPS_TRACK_MINUTES`) and saves tracks every 60 s.

**Parameters:**
- `limit` (number, optional): matching flights to return, 1-10, default 1 (the most recently updated)

**Response:** `{ provider, identifier, generatedAt, windowMinutes, spacingSeconds, count, flights: [{ gufi, callsign, departure, arrival, aircraftType, status, points: [{ time, lat, lon, altitudeFt, speedKt, trackDeg }] }] }`

### GET `/api/fdps/status`
Relay status from `runtime/fdps-status.json`: `connected`, `queue`, `received`, `lastMessageAt`,
`flightPlans`, `flightPlansSnapshotAt`, `tracks` and `tracksSnapshotAt`.

### GET `/api/fdps/messages`
The most recent raw FDPS messages (`limit` 1-500, default 20), newest first, from
`runtime/fdps-messages.ndjson`. The relay rotates that file at `FDPS_MESSAGE_LOG_MB` (default 20).

### GET `/api/trends` (FDPS Live Surge & Anomaly Radar, port 8766)
Served by the standalone Python service `tools/fdps_trends.py` (`npm run fdps:trends`; port configurable
via `FDPS_TRENDS_PORT`, default `8766`; responses carry `Cache-Control: no-store`). Polls
`runtime/fdps-flightplans.json` every 3 seconds, diffs every GUFI across snapshots, and enriches codes
from `tools/world-airports.csv`, `tools/airport-names.json`, `airline_database.json`, and
`runtime/nas-navdb.json` when present. Full guide: [docs/FDPS_TRENDS.md](docs/FDPS_TRENDS.md).

**Example response (abbreviated):**
```json
{
  "airsquawkUrl": "http://localhost:3002",
  "startedAt": "2026-12-28T08:54:35Z",
  "generatedAt": "2026-12-28T09:03:29.120Z",
  "snapshotCount": 36,
  "totals": { "altitude": 171, "cancellation": 57, "reroute": 155, "diversion": 4 },
  "stats": {
    "total": 2198,
    "statuses": { "ACTIVE": 849, "PROPOSED": 754, "COMPLETED": 253, "DROPPED": 164, "CANCELLED": 39 },
    "amendmentRatePct": 62.8,
    "routedFlights": 1675,
    "mostCommonFix": { "code": "JHW", "count": 42, "pct": 2.5, "kind": "VOR", "lat": 42.19, "lon": -79.12, "centre": "ZOB", "centreName": "Cleveland Center" },
    "topFixes": [ { "code": "JHW", "count": 42, "pct": 2.5, "kind": "VOR", "lat": 42.19, "lon": -79.12, "centre": "ZOB", "centreName": "Cleveland Center" } ],
    "cancellationsByAirline": [ { "code": "UAL", "name": "United Airlines", "cancelled": 3, "dropped": 15, "combined": 18, "sessionCancelled": 0, "sessionDropped": 4, "sessionTotal": 4, "totalFlights": 217, "cancelRatePct": 8.3 } ],
    "topDepartures": [ { "code": "KLAX", "name": "Los Angeles Intl", "fullName": "Los Angeles International Airport — Los Angeles, US-CA", "count": 114 } ],
    "topArrivals": [ { "code": "KLAX", "name": "Los Angeles Intl", "fullName": "Los Angeles International Airport — Los Angeles, US-CA", "count": 89 } ],
    "topOperators": [ { "code": "SWA", "name": "Southwest Airlines", "count": 206 } ],
    "topCentres": [ { "code": "ZMA", "name": "Miami Center", "count": 309 } ]
  },
  "airportSurges": [ { "code": "KLAX", "name": "Los Angeles Intl", "fullName": "Los Angeles International Airport — Los Angeles, US-CA", "recent5m": 28, "total30m": 40, "ratio": 4.2, "reroutes": 14, "diversions": 0, "cancellations": 5, "filings": 9, "score": 74.4 } ],
  "centreSurges": [ { "code": "ZAB", "name": "Albuquerque Center", "recent5m": 27, "total30m": 31, "ratio": 5.23, "reroutes": 7, "diversions": 0, "cancellations": 0, "filings": 4, "score": 35.5 } ],
  "events": [ { "id": 12, "time": "2026-12-28T09:03:29Z", "type": "reroute", "severity": "high", "callsign": "AAL378", "gufi": "...", "hex": "...", "dep": "MROC", "depName": "Juan Santamaría Intl", "arr": "KDFW", "arrName": "Dallas Fort Worth Intl", "centre": "ZHU", "centreName": "Houston Center", "operator": "AAL", "summary": "Rerouted (MROC → KDFW)", "detail": { "oldRoute": "...", "newRoute": "...", "acType": "B738" } } ],
  "altitudeEvents": [ { "id": 13, "time": "2026-12-28T09:03:29Z", "type": "altitude", "severity": "info", "callsign": "ASA247", "dep": "KSEA", "depName": "Seattle–Tacoma Intl", "arr": "KBNA", "arrName": "Nashville Intl", "centre": "ZMP", "centreName": "Minneapolis Center", "detail": { "oldAlt": 31000, "newAlt": 37000, "deltaAlt": 6000, "acType": "B738" } } ],
  "timeline": [ { "t": "2026-12-28T09:03:29.120Z", "active": 849, "proposed": 754, "cancelled": 39, "reroutes": 3, "diversions": 0 } ]
}
```

**Top-level fields:**
- `airsquawkUrl`, `startedAt`, `generatedAt`, `snapshotCount` — server metadata and snapshot counter.
- `totals` — cumulative counts by type (`diversion`, `reroute`, `cancellation`, `altitude`, `squawk`).
- `stats` — current snapshot totals, `statuses`, `amendmentRatePct`, `routedFlights`, `mostCommonFix`, `topFixes` (top 15), `cancellationsByAirline` (top 25), `topDepartures`, `topArrivals`, `topOperators`, and `topCentres`.
- `airportSurges`, `centreSurges` — ranked 5-minute vs. 30-minute rolling baseline surge rows (`recent5m`, `total30m`, `ratio`, `score`, `reroutes`, `diversions`, `cancellations`, `filings`, plus enriched `name` and `fullName`).
- `events` — latest 150 non-altitude anomaly events (`diversion`, `reroute`, `cancellation`, `squawk`) with `depName`, `arrName`, `centreName`, plus `oldArrName`/`newArrName` on diversions.
- `altitudeEvents` — latest 150 assigned-altitude changes ≥ 4,000 ft in a separate buffer so they do not evict anomalies; includes `oldAlt`, `newAlt`, `deltaAlt`, `depName`, `arrName`, and `centreName`.
- `timeline` — last 60 snapshot summary points.

---

## Historical Data Endpoints

### GET `/api/position-timeseries-live`
Returns live position time series data.

**Parameters:**
- `resolution` (number, optional): Data resolution in minutes (default: 1)
- `minutes` (number, optional): Minutes to look back (default: 10)

**Response:**
```json
{
  "timeseries": [
    {
      "timestamp": 1700000000000,
      "positions": 42,
      "altitude_avg": 25000
    }
  ]
}
```

---

### GET `/api/historical-stats`
Returns historical statistics for a time range.

**Parameters:**
- `start` (timestamp, optional): Start time
- `end` (timestamp, optional): End time
- `groupBy` (string, optional): Grouping interval ("hour", "day")

**Response:**
```json
{
  "stats": [
    {
      "timestamp": 1700000000000,
      "flights": 150,
      "positions": 7500,
      "airlines": 12
    }
  ]
}
```

---

## Data Sources

### Primary Data Sources
1. **Live Position Feed**: chosen by `dataSource.provider`. The three main supported modes are a
   PiAware/dump1090 receiver (`piaware`), the PiAware simulator (`piaware` at `localhost:8080`) and
   FAA SWIM FDPS (`fdps`); adsb.lol (`adsblol`) is a fourth, secondary mode
2. **Aircraft Database**: S3-stored aircraft registration and type data (236K+ records)
3. **Airline Database**: Static mapping of airline codes to names
4. **Logo Assets**: S3-stored airline and manufacturer logos

### Caching Strategy
- **Position Cache**: In-memory cache with configurable TTL
- **Aircraft Enrichment**: Client-side caching (60 seconds)
- **Flight Data**: 5-second TTL cache
- **Tile Cache**: Disk-backed cache with LRU pruning (5GB limit)

### Rate Limiting
Most endpoints support reasonable request rates. High-frequency polling should implement client-side caching.

---

## Heatmap Visualization Features

The heatmap interface provides advanced visual indicators for aircraft status and movement:

### Aircraft Icon Colors
Aircraft icons are dynamically colored based on vertical movement:
- **Green**: Climbing aircraft (>500 ft/min vertical rate)
- **Red**: Descending aircraft (<-300 ft/min vertical rate)
- **Orange**: Level flight or unknown vertical rate

### Popup Display
Aircraft information popups include:
- **Type**: Aircraft type code (e.g., B738, A320)
- **Age**: Time since last update in seconds (e.g., "45s ago")
- **Background Color**: Light green for climbing, light red for descending

### Track Change Indicators
- **Blue dots**: Appear for 15 seconds when aircraft significantly change heading (>5°)
- **Yellow dots**: Appear for 4 seconds when aircraft change squawk codes

### Long Tracks
- Historical flight tracks are always enabled and update every 15 seconds
- Shows aircraft paths for all visible aircraft on the map

## Error Responses

All endpoints return standard HTTP status codes:
- `200`: Success
- `400`: Bad Request (invalid parameters)
- `404`: Not Found
- `500`: Internal Server Error

Error response format:
```json
{
  "error": "Error description",
  "details": "Additional error information"
}
```

## WebSocket Support
Real-time updates are available via WebSocket connections for live position data (planned feature).

## Version History
- **v1.0**: Initial API with core endpoints
- **v1.1**: Added batch endpoints and improved caching
- **v1.2**: Enhanced analytics and reception analysis
- **v1.3**: Added logo serving and airline database endpoints
- **v1.4**: Heatmap visualization enhancements:
  - Aircraft icons colored by vertical rate (green/red)
  - Enhanced popup displays with type and age information
  - Improved track change indicators
  - Mandatory long tracks with 15-second updates
  - Squawk transitions default changed to 10 minutes