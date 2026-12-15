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
- For **Load arrival**: a Little Navmap database built from your MSFS install
  (`%APPDATA%\ABarthel\little_navmap_db\little_navmap_msfs.sqlite`, or set `LNM_NAVDB`). It is read
  only and stays on your machine.
- For **FAA routes**: the AirSquawk main server with the FDPS feed (`npm start`).

### Settings

| Environment variable | Default | Meaning |
|---|---|---|
| `FS_WEB_PORT` | `8765` | Port for the page and its API |
| `TILE_PROXY` | `http://localhost:3004` | Where `/tile/...` requests are forwarded |
| `AIRSQUAWK_URL` | `http://localhost:3002` | Main server, for FAA routes |
| `LNM_NAVDB` | Little Navmap's MSFS database | Procedures for Load arrival |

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

**Autopilot.** Also in My progress, for your own aircraft:
- **Autopilot:** AP, FD, YD and A/THR lights.
- **Modes:** the active lateral and vertical mode, for example **GPS / ALT**, followed by lights for HDG, NAV, APR, ALT, VS, FLC, SPD and GS.
- **Set:** the selected heading (°M), altitude, vertical speed and speed (IAS or Mach). Each value is lit while its mode is in use.

Some aircraft report approach hold during managed cruise, the default A320neo among them. The page shows APR only when glideslope hold is on as well. Add-ons with their own autopilot, such as Fenix or PMDG, may not report these values.

**Last 5 min.** Small graphs of speed (GS and IAS), course (heading, °T), vertical speed and
throttle for the selected aircraft, or for you when nothing is selected. Grid lines are one
minute apart. For your aircraft, the autopilot's targets are drawn as dashed lines while their
mode is on:
- **Speed graph:** the selected airspeed.
- **Course graph:** the heading bug, converted to true.
- **Vertical speed graph:** the selected vertical speed, or 0 in altitude hold.

History is kept only in the open page, so the graphs fill from the right and start again on a
reload.

**Flight plan.** The filed plan, drawn on the map in magenta and listed with running distance. The
filed plan is the one saved from the World Map, or the last plan loaded from this page once the
sim is flying it. The bold waypoint is the one you are heading to on it, worked out from your
position.

**Flight computer plan.** Shown under the filed plan only when the sim's GPS is flying something
else, for example after a change in the MCDU, EFB or by ATC. It is drawn as a dashed light-blue
line. SimConnect reports only the current leg, not the whole plan, so waypoints fill in as the
GPS reaches them. Until then their rows say "not reported yet". A change in the waypoint count,
or a different waypoint at a known position, starts the list again.

**Load arrival.** Pick a destination's approach, approach transition, arrival (STAR) and enroute
transition. The choices come from the Little Navmap database (see Requirements), and the arrival
list shows only the STARs that serve the approach's runway.
- **Preview:** draws the legs in green with their altitude restrictions. Nothing is sent to the sim.
- **Load into sim:** asks you to confirm first, then writes `runtime/fs-plans/FSLIVEMAP_ARRIVAL.PLN`
  and loads it with `SimConnect_FlightPlanLoad`. This replaces the sim's active plan.
  - **Same destination as the filed plan:** the departure and route are kept, including the SID
    and airways, and only the old arrival and approach are replaced.
  - **Different destination:** the new plan is departure → arrival → approach → destination.
- **Result:** about 10 seconds later the box says whether the GPS is flying the new plan. Aircraft
  whose flight computer keeps its own plan may ignore a plan loaded in flight; the default
  A320neo did in testing. The fallback is to enter the arrival in the MCDU. The World Map's
  `CUSTOMFLIGHT.PLN` is never modified.

**FAA routes.** With the AirSquawk main server running (port 3002), selecting an AI aircraft that
matches a real flight in the FAA FDPS feed draws its filed route in orange dashes. It also lists
the decoded route (airway, SID/STAR or direct for each waypoint) in the Flight plan panel, with a
copy button for the route string. The aircraft's tail number is bold in the table once its route
has been received. Only one route is on the map at a time: while an FAA route shows, your own
plans are hidden.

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
  assigned runway, but never their route. The FAA route is available only for AI flights that
  match a real flight in the FDPS feed. Parked AI aircraft and other players usually have no
  destination.
- **Flight plan changes in the air.** MSFS writes the World Map file only from the World Map, and
  SimConnect gives only the GPS's current leg. A plan changed in the flight computer is therefore
  built up leg by leg in the Flight computer plan section, never all at once.
- **Loading plans.** `SimConnect_FlightPlanLoad` replaces the whole plan, and some aircraft
  ignore it in flight. Neither the page nor SimConnect can add a single procedure to the plan
  already in the flight computer.
- **Autopilot** values are for your aircraft only, and only for aircraft that use the sim's
  standard autopilot variables.
- **Course graph** is heading, not ground track, since the sim reports no track; the two differ by
  the drift angle.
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
| `tools/fs_procedures.py` | Arrivals and approaches from the Little Navmap database, and the `.PLN` builder for Load arrival |
| `tools/fs_flightplan.py` | Reads the World Map `.pln`; also a small Tkinter desktop viewer (plan and aircraft only) |

## API

All on `http://localhost:8765`:

| Route | Returns |
|---|---|
| `GET /api/state` | `{connected, error, objects[], gps{}, plan{info, wps[], file, saved, loaded}, plan_load, t}`. Refreshed once a second. `gps` includes the current leg's positions and the autopilot (`ap_*`); `plan_load` is the last Load arrival result |
| `GET /api/procedures/<icao>` | `{airport, name, stars[{name, runways, transitions}], approaches[{id, name, runway, type, transitions}]}` from the Little Navmap database |
| `POST /api/load-arrival` | Body `{dest, star, transition, approach_id, appr_transition, dep, preview}`. Returns `{legs[], kept[]}`; without `preview` it also writes the plan and queues it for the sim |
| `GET /api/faa/<callsign>` | The FAA FDPS plan with the expanded route, passed through from the main server |
| `GET /api/airport/<code>` | `{id, name, lat, lon, elev, city}` from `world-airports.csv` (ICAO, GPS, local or IATA code) |
| `GET /api/runways/<code>` | Runway ends `[{id, hdg, lat, lon}]` from `runways.json` |
| `GET /api/metar?bbox=s,w,n,e` | METARs in the box, cached 5 minutes per 1° box; boxes over 400 square degrees are refused |
| `GET /tile/<layer>/<z>/<x>/<y>` | Forwarded to the tile proxy |

## Data use

The app reads the live sim state through Microsoft's SimConnect interface and the flight plan
file the sim saves for the user. Airport and runway positions come from the repository's own
local files. Load arrival reads procedures at run time from the Little Navmap database on your
machine, built from your own MSFS install. Nothing from it is copied into the repository.
