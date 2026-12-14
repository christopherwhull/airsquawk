# FS Live Map

The FS Live Map is a separate local web page for Microsoft Flight Simulator 2020. It shows your flight plan, your progress along it, and everything the sim reports around you on the same maps as Heatmap v2.

![FS Live Map overview](../docs/guide/img/fs-live-map.jpg)

## Features

- **Flight Plan**: The plan you set in the MSFS World Map, drawn in magenta and listed with running distance
- **GPS Progress**: Current leg, next waypoint with distance, bearing and time, cross-track error and time to destination
- **Live Traffic**: Every aircraft, helicopter, boat and ground vehicle within 200 km (about 108 nm), with heading, callsign, altitude and speed labels
- **Aircraft Details**: Click an aircraft for squawk, origin and destination, AI state, assigned runway and parking, altitudes, speeds, attitude, wind, gear, flaps, engines and lights
- **Destination Line**: A dashed line from the selected aircraft to its destination airport, with distance, bearing and ETE
- **ILS Feathers**: Localizer feathers on runways the sim's ATC has assigned to arriving aircraft
- **Wind Barbs**: The sim's wind at your aircraft, and real-world airport wind from METARs
- **Decoded METARs**: Hover an airport for its report in plain language, with the raw report underneath
- **Maps and Charts**: Dark, street, satellite and topo base maps, plus FAA VFR sectional, VFR terminal, IFR low and IFR high charts

## Usage

1. Start the tile proxy: `node tile-proxy-server.js` (or `start-all.cmd`)
2. Start the live map: `python tools/fs_web.py`
3. Open http://localhost:8765
4. Start MSFS 2020 and load a flight. The page connects on its own, before or after the sim starts
5. Tick the layers and charts you want in the left panel. The page remembers your choices

Requirements: Windows, Python 3 and the `SimConnect` package (`python -m pip install SimConnect`).

## Screenshots

![Selected aircraft with destination line](../docs/guide/img/fs-live-map-selected.jpg)

United 2004 (KORD → KIND) selected, with its dashed line to Indianapolis and the details panel.

![FS Live Map on the VFR sectional](../docs/guide/img/fs-live-map-sectional.jpg)

The same area on the FAA VFR sectional chart.

## Reading Wind Barbs

- The staff points toward where the wind comes **from**
- Half barb = 5 kt, full barb = 10 kt, pennant = 50 kt
- A circle means calm; a dashed circle means variable direction
- The dot at an airport is the flight category: green VFR, blue MVFR, red IFR, magenta LIFR

## API Endpoints

All on `http://localhost:8765`:

- `/api/state`: Sim objects, your GPS progress and the World Map flight plan (refreshed every second)
- `/api/airport/<code>`: Airport name and position from `tools/world-airports.csv`
- `/api/runways/<code>`: Runway ends from `tools/runways.json`
- `/api/metar?bbox=s,w,n,e`: Airport METARs in the box (cached 5 minutes)
- `/tile/<layer>/<z>/<x>/<y>`: Map tiles, passed through to the tile proxy

## Data Sources

- Live sim state through Microsoft's SimConnect interface
- Your saved World Map plan (`CUSTOMFLIGHT.PLN`)
- Airport and runway positions from local files in `tools/`
- Real-world METARs from aviationweather.gov
- Map tiles and FAA charts from the AirSquawk tile proxy (port 3004)

The app does not read or store the sim's navigation database.

## Limits

- Other aircraft's routes are not available; the sim gives only origin, destination, state and assigned runway
- Changes made in the aircraft's FMS after takeoff are not drawn on the map (the GPS progress panel does follow them)
- Every runway in use gets an ILS feather, even if it has no ILS
- MSFS gives every AI aircraft your own wind, so the sim provides only one wind value
- AI airliners report 0 for ground speed, airspeed and vertical speed, and the heavy flag can be wrong

Full documentation: [FS_LIVE_MAP.md](../docs/FS_LIVE_MAP.md)
