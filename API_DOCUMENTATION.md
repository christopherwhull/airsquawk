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
      "from_squawk": "1200",
      "to_squawk": "1234",
      "timestamp": 1700000000000,
      "altitude": 15000
    }
  ]
}
```

---

### GET `/api/reception-range`
Returns reception range analysis by bearing and altitude.

**Parameters:**
- `hours` (number, optional): Hours to look back (default: 24)

**Response:**
```json
{
  "bearing": {
    "0": { "max_range": 250, "count": 45 },
    "15": { "max_range": 275, "count": 52 }
  },
  "altitude": {
    "0-4999": { "max_range": 150, "count": 120 },
    "5000-9999": { "max_range": 200, "count": 95 }
  }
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
Returns cache statistics and connectivity status.

**Response:**
```json
{
  "positionCache": {
    "size": 1250,
    "lastUpdate": 1700000000000
  },
  "aircraftCache": {
    "size": 500,
    "ttl": 60
  },
  "s3": {
    "readBucket": "connected",
    "writeBucket": "connected"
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
| GET / POST | `/api/sim/spacing` | Landing spacing: `{"seconds": 75}` (30–600) or `{"nm": 3}` (1.5–15) |
| GET / POST | `/api/sim/speeds` | Approach speeds: `ils_max_kt` (140–250), `ils_min_kt` (120–250), `landing_kt` (100–200) |
| POST | `/api/sim/restart` | Save the simulator's state and restart it with the same arguments |
| GET | `/api/airport/:icao` | Airport name (FAA names, plus the Canadian and international airports) |
| GET | `/api/ils` | Active ILS approaches, for drawing |
| GET | `/api/incidents` | Incident log. Filters: `since`, `type`, `airport`, `flight`, `limit` |
| GET | `/api/flightplans?fields=hex,phase,atc` | All flight plans. `fields` trims each one to the keys listed: the full list is about 780 KB, the trimmed one about 66 KB |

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

### Simulator speed

The simulator's `/data/aircraft.json` includes `sim_now` (the sim clock) and
`sim_speed` (the `--speed` it runs at). `now` stays on wall-clock time. See
[docs/SIM_ATC.md](docs/SIM_ATC.md#running-faster).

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
1. **Live Position Feed**: Real-time ADS-B data from PiAware/dump1090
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