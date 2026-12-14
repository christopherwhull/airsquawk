# FS Live Map (Microsoft Flight Simulator 2020)

A small local web page that shows what is happening inside a running copy of Microsoft Flight
Simulator 2020: your flight plan and your progress along it, every aircraft, helicopter, boat and
ground vehicle the sim reports around you, the runways the sim's ATC is using, and wind.

It is separate from the AirSquawk dashboard. It shares only the tile proxy (for the map
background and FAA charts) and the local airport and runway files in `tools/`.

## Running it

1. Start MSFS 2020. The page waits for the sim and connects on its own, so the order doesn't matter.
2. Start the tile proxy if it isn't already running (`start-all.cmd` starts it too):
   ```
   node tile-proxy-server.js
   ```
3. Start the live map server:
   ```
   python tools/fs_web.py
   ```
4. Open http://localhost:8765.

Without the tile proxy the map background is blank, but aircraft and everything else still show.

### Requirements

- Windows, Python 3, and the `SimConnect` package (`python -m pip install SimConnect`). Only the
  `SimConnect.dll` that the package ships is used; the app talks to it directly through `ctypes`.
- `tools/world-airports.csv` (the OurAirports airport list) for destination lines and runway lookups.
- `tools/runways.json` for ILS feathers. It is licensed or downloaded nav data, so it stays local
  and is never committed. Without it, the feathers don't appear and everything else works.
- An internet connection for the Leaflet library, map tiles and METAR weather.

### Settings

| Environment variable | Default | Meaning |
|---|---|---|
| `FS_WEB_PORT` | `8765` | Port for the page and its API |
| `TILE_PROXY` | `http://localhost:3004` | Where `/tile/...` requests are forwarded |

Pass a `.pln` path as the first argument to show a plan other than the World Map one.

## What the page shows

**Map.** Dark, street, satellite or topo background, the same tiles and styling as
`heatmap-v2.html`, with optional FAA VFR sectional, VFR terminal, IFR low and IFR high charts.
Each chart only draws within its zoom range (IFR high from zoom 5, IFR low 7, VFR sectional 8,
VFR terminal 10). The page remembers your map choices.

**Objects.** Your aircraft in yellow, airborne aircraft green, parked aircraft grey,
helicopters blue, boats teal and ground vehicles brown. Icons turn with heading. Labels show
callsign, altitude in hundreds of feet, ground speed and type. Boats and ground vehicles start
hidden.

**Table.** Every visible object, sortable by any column: callsign, type, tail, squawk, origin,
destination, AI state, altitude, height above ground, speeds, vertical speed, heading, and
distance and bearing from you.

**Selected object.** Click a marker or table row for the full detail: title, squawk, route, AI
state with assigned runway and parking, position, altitudes, true and magnetic heading, pitch and
bank, ground speed, IAS, TAS and Mach, vertical speed, wind, gear, flaps, spoilers, engines,
throttle and lights. A dashed line runs to its destination airport, labelled with distance,
bearing and an ETE once it is moving.

**My progress.** The leg the sim's GPS is flying, the next waypoint with distance, bearing and
time, cross-track error and time to destination.

**Flight plan.** The plan saved from the World Map, drawn on the map in magenta and listed with
running distance. The GPS's current leg is highlighted.

**ILS (runways in use).** Localizer feathers, in the heatmap-v2 style, on every runway the sim's
ATC has assigned to an arriving aircraft. Hover a feather for the approach course and the
aircraft assigned to it.

**Wind.** The sim's wind at your aircraft, plus real-world wind from airport weather reports
(METARs, from aviationweather.gov) at each airport in view. Wind is drawn as standard wind barbs:
the staff points toward where the wind is coming from, and the feathers give the speed rounded
to 5 kt (half barb 5 kt, full barb 10 kt, pennant 50 kt). Barbs are coloured by speed, and a
plain circle means calm (a dashed circle means variable direction). Hover an airport for its
report decoded into plain language (time and age, wind and gusts, visibility, weather, cloud
layers and ceiling, temperature and dew point in °C and °F, altimeter, sea-level pressure, last
hour's precipitation, flight category), with the raw report underneath. The dot in each airport symbol is the flight category:
green VFR, blue MVFR, red IFR, magenta LIFR. Hover for the full report.

## Limits

- **Range.** The sim reports objects within 200 km (about 108 nm) of you, the most SimConnect allows.
- **Other aircraft's routes.** SimConnect gives AI aircraft's origin, destination, state and
  assigned runway, but never their route. Parked AI aircraft and other players usually have no
  destination.
- **Flight plan changes in the air.** The flight plan comes from the file MSFS saves when you
  set a plan in the World Map. Changes made later in the aircraft's FMS or GPS are not in that
  file. The GPS progress panel does reflect them, because it reads the GPS directly.
- **ILS.** Neither data source says which runways have an ILS, so every runway in use gets a
  feather, including runways with only visual or non-precision approaches.
- **Wind.** MSFS gives every AI object the user's own wind, so the sim provides only one wind
  value. The page skips those copies. Airport wind is real-world weather, so it matches the sim
  only when the sim is set to live weather.
- **AI speeds.** AI airliners report 0 for ground speed, airspeed and vertical speed, and the
  sim's heavy flag can be wrong (A320neos marked heavy).
- **Pitch and bank** signs have not been checked against the sim and may be reversed.

## Files

| File | Purpose |
|---|---|
| `tools/fs_web.py` | Web server: polls the sim, serves the page and the API, forwards tiles |
| `tools/fs_web/index.html` | The page (Leaflet) |
| `tools/fs_traffic.py` | SimConnect client through `ctypes`. Run it on its own for a console list of nearby objects |
| `tools/fs_flightplan.py` | Reads the World Map `.pln`; also a small Tkinter desktop viewer (plan and aircraft only) |

## API

All on `http://localhost:8765`:

| Route | Returns |
|---|---|
| `GET /api/state` | `{connected, error, objects[], gps{}, plan{info, wps[]}, t}`. Refreshed once a second |
| `GET /api/airport/<code>` | `{id, name, lat, lon, elev, city}` from `world-airports.csv` (ICAO, GPS, local or IATA code) |
| `GET /api/runways/<code>` | Runway ends `[{id, hdg, lat, lon}]` from `runways.json` |
| `GET /api/metar?bbox=s,w,n,e` | METARs in the box, cached 5 minutes per 1° box; boxes over 400 square degrees are refused |
| `GET /tile/<layer>/<z>/<x>/<y>` | Forwarded to the tile proxy |

## Data use

The app reads the live sim state through Microsoft's SimConnect interface and the flight plan
file the sim saves for the user. It does not extract or store the sim's navigation database.
Airport and runway positions come from the repository's own local files.
