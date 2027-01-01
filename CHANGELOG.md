# Changelog

All notable changes to the Aircraft Dashboard project will be documented in this file.

## [Unreleased]

### Added
- FDPS Live Surge & Anomaly Radar (`python -X utf8 tools/fdps_trends.py` / `npm run fdps:trends`, port 8766; [docs/FDPS_TRENDS.md](docs/FDPS_TRENDS.md)):
  - polls `runtime/fdps-flightplans.json` and diffs every GUFI across snapshots for diversions, route amendments/reroutes (with inline old/new route diff), cancellations/drops, and emergency squawks (`7500`/`7600`/`7700`)
  - enriches airport codes (`tools/world-airports.csv` + `tools/airport-names.json`), FAA ARTCC/facility codes (CONUS, oceanic/CERAP, Canadian ACCs), and airline ICAO codes (`airline_database.json`) across events, tables, tooltips, and search
  - separates altitude reassignments (`≥ 4,000 ft`) into a dedicated scrollable, filterable table (`All / Climb ↑ / Descent ↓`) and its own `altitudeEvents` array in `/api/trends` so they do not crowd out anomalies
  - adds **Most Common Flight Plan Fixes (Live)** (`topFixes` / `mostCommonFix` / `routedFlights`) classified via `runtime/nas-navdb.json`, with a **Top Fix** KPI card
  - adds **Cancellations by Airline** (`cancellationsByAirline`) with `CANCELLED`/`DROPPED` counts, session transitions, cancel rate %, and **All / Cancel Only** toggle
  - aligns **Busiest Departure Airports**, **Busiest Arrival Airports**, **Top Operators**, and **Busiest Centers** in a dedicated single-column 4-card rankings row
  - detects 5-minute airport and ARTCC activity surges against a 30-minute rolling baseline
  - clickable callsigns link directly into AirSquawk's Flight Plan Lookup page
- FS Live Map for Microsoft Flight Simulator 2020 (`python tools/fs_web.py`, port 8765; [docs/FS_LIVE_MAP.md](docs/FS_LIVE_MAP.md)):
  - your World Map flight plan (`CUSTOMFLIGHT.PLN`) and GPS progress
  - every aircraft, helicopter, boat and ground vehicle within 200 km, read through SimConnect with `ctypes` (`tools/fs_traffic.py`), with squawk, origin and destination, AI state, speeds, attitude, gear, flaps and lights
  - a dashed line to the selected aircraft's destination airport
  - ILS feathers on runways the sim's ATC has assigned to arrivals
  - wind barbs for the sim's wind and for real-world airport METARs from aviationweather.gov, with a plain-language METAR decode
  - base maps and FAA charts from the tile proxy, as on heatmap v2
  - a small Tkinter viewer for the flight plan (`tools/fs_flightplan.py`)
  - FAA FDPS routes for selected AI aircraft that match real flights, with a decoded waypoint list and a copy button (also on the aircraft tracker)
  - autopilot readout: AP/FD/YD/A/THR, active lateral and vertical modes, selected heading, altitude, vertical speed and speed
  - last-5-minute graphs of speed, course, vertical speed and throttle, with autopilot targets as dashed lines
  - the flight computer's plan, listed under the filed plan and drawn in dashed blue when they differ, built leg by leg from the GPS
  - Load arrival: approach, STAR and transitions from the Little Navmap database (`tools/fs_procedures.py`), preview on the map, and load into the sim with `SimConnect_FlightPlanLoad`, keeping the filed route; the page reports whether the sim applied it
- World navigation data fallback for FDPS routes from Little Navmap's MSFS database, including foreign SIDs and STARs (`lib/world-navdb.js`).
- `npm run clean:logs` (`tools/clean-logs.js`): deletes old dated logs and trims growing logs and the simulator's event logs; dry run unless `--apply`.
- Guide: FS Live Map section with screenshots.

## [4.0.0] - 2026-12-13

### Added
- Calculated flight phase for FDPS aircraft and flight plans (climb, cruise, descend, approach, landed, proposed, dropped, cancelled) from altitude, vertical rate between position reports (`baro_rate`), assigned altitude and CIFP destination distance.
- Aircraft tracker: full departure and destination airport names, and an aircraft type line (type code, model, registration).
- Guide: live data section with a tracker screenshot of FDPS flight SIA7445 and its filed lat/long waypoints.
- FAA SWIM FDPS as a live data source (`dataSource.provider: 'fdps'`): `tools/fdps-relay.js` merges FIXM flight messages per GUFI into `runtime/fdps-flightplans.json`, and the dashboard shows FDPS positions within `fdpsRadiusNm` (0 for the whole feed) with callsigns, flight plans and ATC-assigned squawks. `npm run configure:data-source` switches between piaware, adsblol and fdps.
- FDPS flight plan routes expanded into SID, en-route and STAR waypoints with the FAA CIFP (`lib/nas-navdb.js`, `lib/nas-route.js`, `npm run navdb:build`), plus `next_fix` and the aircraft's last FDPS position. The CIFP zip is downloaded by hand into `tools/` and stays local.
- `GET /api/data-source` (`provider`, `simulated`); every page hides the SIMULATED DATA banner when the source is live traffic.
- FDPS test harness (`npm run fdps:harness`) and FDPS API routes under `/api/fdps/`.

### Changed
- In FDPS mode `/api/squawk-transitions` and the Squawk page show live transitions only (`source: 'live'`, `liveSince`).
- `/api/aircraft` and `/api/aircraft/:hex` serve tracked aircraft for remote sources (adsb.lol, FDPS).
- The Pages menu opens with Alt+P on every page.

### Fixed
- Live squawk transitions are merged with stored history from process start, not from the start time restored from the state file.
- `/api/config` `isSimulator` is no longer true for remote sources.
- Live page Type column showed the feed's message source (`fdps`, `adsb_icao`) instead of the aircraft type.
- Home page script error from a leftover menu script; tracker and flight plan lookup no longer show 0.0000 / NaN for airports outside the CIFP.

## [3.5.0] - 2026-12-12

### Added
- Dedicated dashboard pages for Live, Airlines, Flights, Positions, Squawk, Reception and Cache Status with a shared Pages menu.
- Reception analysis with bearing, altitude and 3D altitude coverage, preset windows, custom time ranges, unique-aircraft counts and receiver coordinates.
- Cache Status dashboard combining server caches, reference databases, heatmap statistics, logo coverage, S3 operations and recent processing times.
- Automatic en-route IFR/IFR conflict resolution with temporary 12 nm, 45-degree `SEPxxxx` fly-to fixes while retaining later route fixes; IFR/VFR conflicts continue to use vertical resolution.
- Updated tracker handling for callsign and registration searches, including N-numbers.

### Changed
- Aircraft tracker zoom now follows Heatmap v2 behavior: it centers at `max(current zoom, 8)` instead of repeatedly resetting a user-selected closer zoom.
- Heatmap and tracker pages show ATC separation vectors as `vector` next fixes and draw the temporary fix clearly on the tracker.
- API metadata and project references now document page routes, cache/reception response fields, simulator speed behavior, log locations and the published HTML guide.

### Fixed
- Reception endpoint custom time ranges, string coordinate/altitude handling and 3D altitude display.
- Squawk transition merging, current live snapshot freshness and N-number enrichment.
- Tracker searches no longer remain at "Searching…" when the simulator is unavailable or the aircraft is not live.
- Cache, reception and tracker guide screenshots now reflect the current layouts and use IFR chart tiles without a street-map haze.

## [3.0.0] - 2026-12-12

A new major version: the simulator flies international routes (North Atlantic
Tracks and US airways), flights can be diverted, ATC has spacing, speed and
STAR controls, and the dashboard is redesigned in the heatmap v2 style with a
Pages menu on every page. Rules: [docs/SIM_ATC.md](docs/SIM_ATC.md).

### Changed
- **Dashboard redesigned** (`public/index.html`, `public/style.css`): header bar with the Pages menu, segmented tabs and time controls, stat tiles and compact tables. The old logo header and teal theme are gone
- **Every aircraft hex code and callsign links to the tracker** (`/tracker?hex=`, or `?q=` by callsign) on the dashboard, arrival sequence, insert flights, flight plan lookup, divert and heatmap v2. Arrival sequence and insert flights linked to Flight Plan Lookup before
- The tracker opens on `?hex=` or `?q=` as well as `#hex`

### Added
- **Self-documenting API**: routes carry their description inline (`lib/route-docs.js`). `GET /api` lists every route with its description, and `GET /api/openapi.json` serves the same as OpenAPI 3. The simulator-proxy routes, flight-plan routes and API v2 are described so far.
- `__tests__/route-docs.test.js`: fails on shadowed routes, on simulator/v2 routes losing their description, or on the count of undescribed routes going up.
- `project.json` and `api-hints.json` hints files.
- **Divert** (`/divert`, `GET` and `POST /api/sim/divert/:hex`): send an airborne IFR flight to another airport by its filed route from the departure airport or direct, onto a chosen STAR entry and ILS runway. Runways into the wind are highlighted. The tracker has a **Divert…** button
- **International routes**: Dublin, Heathrow, Munich, Paris CDG, Dubai, Haneda and Singapore (`tools/airports-intl.json`), to and from North American airports up to 9,000 nm, with Aer Lingus, Emirates, JAL, ANA and Singapore Airlines. Generated (not published) SIDs and STARs
- **North Atlantic Tracks**: pulled from the FAA NMS portal at every sim start (cached in `tools/nat-tracks.json`); transatlantic flights fly a track open in their direction at one of its levels
- **ATC controls**: landing spacing (`/api/sim/spacing`), approach speeds (`/api/sim/speeds`), STAR open/close and moving a runway's arrivals (`/api/sim/runways`)
- **Tracker**: arrival waypoints, flown track (toggle), other aircraft (toggle), icons by size class and IFR/VFR
- **International flights fly US airways** at the North American end (filed-route fixes, then the SID or STAR picked from them), around the North Atlantic Track or great circle
- **Dashboard** restyled in the heatmap v2 theme, with the same **Pages** menu; heatmap v2 has the menu too, and its links for a selected aircraft open the tracker, flight plan or divert page on it (`/tracker?hex=`)
- `tools/test_endpoints.py`: divert choices and refused diverts, spacing, speeds and international airport names
- **Landed flights**: `GET /api/flightplan/hex/:hex` (and the simulator's `/data/flightplan/:hex`) return 410 with the landing record (runway, time, flight time, procedures) for a flight that has landed, instead of a bare 404. The simulator keeps the latest 2,000 landings, primed from `tools/landings.ndjson` on start. The Flight Plan Lookup page shows "has landed" with those details, including when a flight lands while you watch.

### Fixed
- `GET /api/aircraft/:icao24` (aircraft database) could never run: `GET /api/aircraft/:hex` (simulator) matched first and returned 404 or 502. The simulator route now falls through to the database when it doesn't have the aircraft or isn't running.
- A filed-route divert joined the route at its first fix ahead, which could mean a long dogleg (Colorado to Boston went 350 nm north to Wyoming first). It now joins at the earliest fix on the way that keeps the trip within 8% of the shortest join
- Inserted flights got a random airline, such as Southwest into O'Hare or to Singapore. They now get one that serves the airports
- Published STARs and transitions are picked by the direction a flight arrives from, not by wind alone
- Simulator: flights stuck at their destination's approach altitude far from it, stale landing runways, the watchdog skipping them, climbs past top of descent, and restored waypoint indexes pointing at the wrong fix.

## [2.6.0] - 2026-12-11

Full rules: [docs/SIM_ATC.md](docs/SIM_ATC.md). How the sim differs from real
operations: [docs/SIM_VS_NAS.md](docs/SIM_VS_NAS.md).

### Added
- **Go-around phase**: a go-around flies runway heading, climbs to at least 3,000 ft AGL and goes 5 nm, then rejoins from the least-loaded intercept fix at least 10 nm away. It shows as "Go Around" on every page
- **Landing separation**: a landing 30–89 s behind the previous one on the same runway now lands and logs a `separation` incident. Under 30 s still goes around
- **Departure rule**: a departure needs its runway to have had no landing for 60 s, as well as no departure for 60 s and no arrival due within 90 s
- **Runway and approach commands**: `POST /api/sim/runways` with `close`, `open`, `approach_on`, `approach_off` or `approach_reset`, and `GET /api/sim/runways/:icao`.
  - Closing a runway sends aircraft on its final around.
  - Opening an approach reassigns arrivals across all open approaches.
  - With every runway closed, arrivals hold and departures wait.
  - Settings persist across sim restarts
- **Insert flights page** (`/insert-flights`): add flights to any airport through `POST /api/sim/flights`. The page shows that airport's live arrival load, and has a Runways card with close, open and approach controls and a last-hour average landing gap for each runway. An airport diagram under the Flights card shows open, closed and landing runways
- **Departure inserts**: `"phase": "departure"` in `POST /api/sim/flights` puts the flight on the ground at its departure airport. It takes off under the departure rules with a full SID/route/STAR plan
- **Canadian airports**: CYYZ, CYVR, CYYC, CYUL, CYEG, CYWG, CYOW, CYQB, CYXU and CYHZ, from OurAirports data (`tools/build-canada-airports.py` → `tools/airports-canada.json`)
- **Generated SIDs and STARs for the Canadian airports**: `SIMARR*` and `SIMDEP*`, one per compass quadrant, with 6-character `SIM`-style fix names. They are made up for the simulation, not the published procedures
- **`--speed N`**: runs the sim clock N times faster with the same 1 s steps, so the ATC rules are unchanged. `aircraft.json` keeps wall-clock `now` and adds `sim_now` and `sim_speed`. The sim time is carried across restarts
- **Tracker**: phase labels for every phase, Hold and Landed filters, holding position and release estimate, and next fix, departure and landing runways
- **Incident log**: `tools/incidents.ndjson`, read with `/api/incidents`. It records go-arounds, separation, conflicts, off-airport landings, and runway and approach changes
- **Arrivals board holding**: shows each holder's place in the queue, time held and release estimate
- **Heatmap v2**: the "Headed to" next fix for the selected aircraft, and ILS feathers on active runways (`/api/ils`)
- **`/api/flightplans?fields=`**: trims each plan to the keys listed (about 66 KB instead of 780 KB for the tracker's phase poll)
- **Endpoint tester**: `tools/test_endpoints.py` covers the API v2 and simulator endpoints

### Documentation
- **`docs/SIM_ATC.md`**: the simulator's ATC rules, runway control, flight insertion, Canadian procedures and `--speed`
- **`docs/SIM_VS_NAS.md`**: how the simulator differs from real National Airspace System operations
- **README**: the simulator options table now lists the real options, and the simulator description no longer claims a range limit, direction-of-flight altitudes or emergencies, which this sim doesn't have

## [2.5.0] - 2026-12-11

### Added
- **API v2** and the streaming heatmap (`/heatmap-v2`), and the aircraft tracker page
- **S3 worker threads** for heavy S3 jobs, off the main server thread

### Fixed
- Server load issues under heavy traffic

## [2.4.1] - 2026-12-10

### Fixed
- **Arrival board "Error: Fetch failed"**: `/api/flightplans` previously proxied directly to the simulator's `/data/flightplans.json` endpoint. The simulator's single-threaded HTTP server blocks while serializing 500+ aircraft, causing the connection to drop before the response is complete. The endpoint now serves immediately from Node's in-memory flightplan cache (60-second TTL), and kicks off a background warm-up fetch for any visible airline aircraft not yet cached (up to 50 per request), so the arrival board fills in over time without ever timing out
- **Flightplans disappearing from arrival board**: `FP_CACHE_TTL_MS` was 5 seconds — shorter than the 5-second poll interval — so cached entries expired between requests and flights vanished from the board. TTL raised to 60 seconds; flights now stay on the board for the full approach
- **Simulator crash on flightplan request after state restore**: `IFRFlight.from_state()` uses `object.__new__(cls)` to bypass `__init__` when restoring saved state, but never initialized `_fp_cache` and `_fp_cache_key`. Any subsequent flightplan request against a restored flight raised `AttributeError: 'IFRFlight' object has no attribute '_fp_cache'`. Both attributes are now initialized to `None` in `from_state()`

## [Unreleased]

### Added
- **Full-stack start script**: new `tools/start-all.py` (`npm run start:all`, or `start-all.cmd`) starts SeaweedFS, the PiAware simulator, tile proxy, GeoTIFF server and dashboard in order, waiting for each port; skips services already running; logs each to `runtime/logs/<name>.log`; and stops the ones it started on Ctrl+C. `--no-sim` (`npm run start:all:receiver`) uses a real receiver. `npm run start:all` previously needed `concurrently`, which was not installed
- **PiAware Simulator**: New `tools/piaware-simulator.py` (`npm run start:piaware-sim`) serves a dump1090-fa-compatible `/data/aircraft.json` + `/data/receiver.json` with simulated ADS-B traffic — real ICAO24 hex codes sampled from the OpenSky cache (so registration/type/operator enrichment resolves), dead-reckoned flight dynamics with climbs/descents/turns, range-based RSSI, edge spawn/despawn, and occasional squawk changes. Enables full dashboard development and demos without a receiver (`PIAWARE_URL=http://localhost:8080/data/aircraft.json`)
- **OpenSky Database Downloader (restored)**: Recreated the missing `download_opensky_db.py` referenced by `lib/aircraft-database.js` as `tools/download_opensky_db.py` (`npm run download:opensky`) — downloads the OpenSky Network aircraft database (~90 MB CSV, ~520k rows) with retrying truncation-safe transfers and builds the `opensky_aircraft_cache.json` consumed for ICAO24 → registration/type/operator lookups
- **Automated Node.js Installer**: New cross-platform `tools/install-nodejs.py` installs the latest Node.js LTS from nodejs.org to a per-user location (no admin rights), adds it to the user PATH (Windows) or symlinks into `~/.local/bin` (Linux/macOS), verifies `node`/`npm`, and detects the Windows PowerShell execution-policy issue that blocks `npm` (`--set-ps-policy` to fix)
- **Automated S3 Server Installer**: New cross-platform `tools/install-s3-server.py` (`npm run install:s3`) installs SeaweedFS as the project's S3-compatible object store — downloads the `weed` binary, generates credentials, registers an auto-start service (Scheduled Task / systemd / LaunchAgent), creates all six required buckets, and health-checks the endpoint. Status check via `npm run install:s3:status`. Volume files are capped at 1 GB (`--volume-size-mb`) instead of SeaweedFS's 30 GB default so every bucket collection gets writable volume slots on modest disks (the default caused "No writable volumes" errors once the first collection consumed all slots).
- **SeaweedFS Setup Guide**: New `SEAWEEDFS_SETUP.md` covering the automated installer, architecture, bucket management, dashboard integration, and migration from MinIO

- **Simulator scale and realism**: `tools/piaware-simulator.py` now defaults to 500 aircraft out to 500 statute miles (new `--radius-mi`). Light aircraft follow VFR/IFR hemispheric cruising altitudes (VFR local traffic at 500–2,500 ft), use light-aircraft climb/descent rates, and re-level after changing direction. Every IFR aircraft gets a unique discrete squawk. One aircraft per minute declares an emergency (7700/7600/7500 with the matching `emergency` field) and resumes its normal code after a random 20 s–4 min (`--emergency-every`, `--emergency-duration`)

### Changed
- **Heatmap small-plane icons**: private light aircraft (types mapped to the Cessna or small-twin icon) now all use the Cessna icon; the same types in airline service (a named airline or an airline-style callsign) use the small-twin icon. Added about 60 missing light-aircraft type codes (SR22T, TBM, Kodiak, Van's RVs, Air Tractors, DA62 and others); Maule `M7` and Diamond `DA36` moved off the military-jet icon; Cessna `C441` remapped from swept jet to twin, and `C425` added
- **Airliner icon**: removed the horizontal bar and dots
- **Simulator turns**: aircraft turn through a set heading change (10–90°) and roll out, instead of turning for minutes at a time and flying circles
- **S3 Server: MinIO → SeaweedFS**: MinIO discontinued community binary downloads in late 2025 (all current downloads are license-enforced Enterprise builds), so SeaweedFS (Apache-2.0) is now the recommended S3 server. The S3 gateway runs on port 9000, so existing dashboard configuration is unchanged. `MINIO_SETUP.md` is deprecated and kept for reference (Docker images of pre-October-2025 community tags still work)

### Fixed
- **Dashboard server stalls under heavy traffic**: with 500 aircraft the server ran at 100% CPU and requests took up to minutes. Three causes, all fixed: (1) the manufacturer-logo lookup scanned the whole airline database for every aircraft on every 1 s poll; it now uses a name index. (2) Every poll stored every aircraft's position for 24 h, so memory and the 30 s `dashboard-state.json` write grew without limit; positions are now stored at most once per aircraft per 5 s (or on a squawk change), and the state file is written without indentation. (3) The position cache re-filtered and re-indexed all 7 days of positions on every added position; that cleanup now runs at most once a minute. CPU dropped to about 7% and `/api/squawk-transitions` from 229 s to under 0.2 s
- **Squawk still missing from heatmap popups**: the position cache dropped `squawk` and `category` when storing live positions, and `/api/squawk` returned the first code it found (which could be days old) rather than the newest. Both fixed
- **Broken Cessna icon**: `public/icons/cessna.svg` drew a jumble of shapes; replaced with a light single-engine silhouette
- **Heatmap moving icons all looked the same**: the type-to-icon mapping (from dump1090-fa) was missing most modern common typecodes — A320 family/A20N, B739/B38M/B787/B77L, E-Jets, A220 (BCS1), ATR/Dash-8, and all GA Cessna singles — so nearly every aircraft fell back to the generic icon. Added ~70 mappings (airliner, heavy_2e/4e, jet_swept, twin_small/large, cessna), and the ADS-B emitter `category` is now passed to the icon chooser (and stored on live position records) as a fallback for unmapped typecodes
- **Reception Range by Bearing chart sparse/incorrect**: `/api/reception-range` preferred flight **start/end points** (2 per flight) over the position cache, so the polar chart was built from a couple dozen points covering only a few bearings. It now uses the position cache's full tracks (which carry lat/lon/alt for every report) and only falls back to flight endpoints when the cache is empty
- **Squawk missing from heatmap popups / flight lookups**: live position records never included the squawk code (`/api/flight` and `/api/squawk` read it from the position cache), so popups showed "—" once S3-restored records aged out. Live positions now carry `squawk`
- **Squawk page always empty**: two bugs — (1) the squawk aggregator parsed `piaware_aircraft_log_YYYYMMDD_HHMM.json` filenames as **local time** while the server writes them with **UTC** components, so on any non-UTC machine recent files appeared hours in the future and were filtered out of every time window; filenames are now parsed as UTC (matching the historical-stats aggregator). (2) `/api/squawk-transitions` cached each result **forever**, so even valid data would never refresh without a server restart; cache entries now expire after 60 s
- **Flights page missing airline logos**: `/api/flights` only enriched flights loaded from S3 flight files with `airlineLogo`/`manufacturerLogo`; live in-memory flights skipped logo/type enrichment entirely and even replaced already-enriched file records with the same key. Live flights now get the same airline name/logo, type, and manufacturer enrichment (covered by a new unit test)
- **Flights table rows corrupted on refresh**: the row-reuse optimization kept existing `<tr>` nodes (keyed by flight) but appended a fresh set of 21 cells without removing the stale ones, so any flight whose key stayed stable across refreshes (e.g. completed flights) grew to 42/63/... cells and visually broke the end of its row. Reused rows are now cleared before the new cells are appended
- **Inconsistent Age in heatmap aircraft popups**: the live-marker update replaced the `_posData` object identity on every poll, so the 1 Hz flight poller started on hover kept rebuilding the popup/tooltip from a stale captured object — Age flickered between fresh and frozen values. The live update now merges in place, the flight poller reads the marker's current position object, and the Age calculation normalizes epoch-seconds / epoch-milliseconds / ISO timestamps (with small clock-skew tolerance)

## [2.1.0] - 2025-12-06

### Added
- **Enhanced Heatmap Visualization**: Aircraft icons now dynamically color-code based on vertical rate (green for climbing >500 ft/min, red for descending <-300 ft/min)
- **Improved Aircraft Popups**: Added aircraft type display and changed "seen" to "age" showing seconds since last update
- **Popup Background Colors**: Light green background for climbing aircraft, light red for descending aircraft
- **Extended Track Indicators**: Blue dots now display for 15 seconds (up from 3 seconds) when aircraft change heading significantly
- **Mandatory Long Tracks**: Historical flight tracks are now always enabled and update every 15 seconds for all visible aircraft

### Changed
- **Squawk Transitions Default**: Changed default time window from 24 hours to 10 minutes (600 seconds) for more responsive squawk change monitoring

### Technical Details
- **Icon Coloring**: CSS filters applied to SVG aircraft icons based on calculated vertical rate
- **Popup Enhancement**: Background colors and additional type information improve aircraft identification
- **Track Visualization**: Persistent long tracks provide better situational awareness of aircraft movement patterns

## [2.0.0] - 2025-12-02

### Added
- **S3 Gap Analysis**: `tools/test_s3_structure.py` now detects gaps > 1 hour with clear UTC reporting and newest/oldest file summaries across both buckets
- **AI Helper Documentation**: Added `docs/AI_HELPER.md` and wiki drafts to streamline collaboration with GitHub Copilot (GPT-5)

### Changed
- **PiAware Status Endpoint**: `/api/piaware-status` now reads from `/data/aircraft.json` and returns receiver position alongside aircraft counts
- **Test Stability**: Python test runners updated with server-uptime gating for squawk-related checks (waits ~3 minutes after startup)

### Fixed
- **node-fetch Compatibility**: Resolved CommonJS import issue by pinning `node-fetch@2`
- **Zero-Aircraft Bug**: Fixed aircraft count incorrectly reading HTML root instead of JSON endpoint

## [1.2.0] - 2025-12-01

### Added
- **S3 Database Enrichment**: Complete overhaul of aircraft data enrichment to use comprehensive S3-stored databases instead of local files and external APIs
- **Aircraft Type Database Integration**: Added `aircraft_type_database.json` (236,752 entries) from S3 for primary aircraft type and registration lookup
- **Airline Database Integration**: Added `airline_database.json` (5,774 entries) from S3 for comprehensive airline name lookup
- **Enhanced Enrichment Pipeline**: Reordered enrichment priority to use S3 databases first, then ICAO cache, then PiAware API as fallback
- **Database Caching**: In-memory caching of S3 databases for improved performance and reduced API calls

### Changed
- **Aircraft Tracker Enrichment**: Modified `aircraft-tracker.py` to load and use S3 aircraft type database as primary enrichment source
- **Lookup Functions**: Updated `airline_lookup.py` and `registration_lookup.py` (both root and tools versions) to load from S3 databases
- **Enrichment Priority**: S3 databases now take precedence over individual ICAO cache files and external API calls

### Technical Details
- **Database Sources**: `aircraft_type_database.json` and `airline_database.json` from `aircraft-data` S3 bucket
- **Coverage**: 236K+ aircraft registrations/types, 5.7K+ airline codes with comprehensive global coverage
- **Performance**: Single database load vs. individual file fetches, reduced external dependencies
- **Reliability**: Automatic fallback to local files and PiAware API when S3 unavailable

## [1.1.1] - 2025-12-01

### Fixed
- **Cache Status Tab**: Fixed non-functional Cache Status Tab by adding missing HTML content, JavaScript handlers, and API integration for displaying heatmap cache statistics and cache clearing functionality.
- **Tab Documentation**: Added comprehensive tab inventory comment in index.html documenting all 8 dashboard tabs for future maintenance.

### Changed
- **Dashboard Tabs**: All tabs now fully functional with proper content loading and user interactions.

## [1.1.0] - 2025-11-30

### Added
- **Logo Media Pack Generator**: New script (`tools/create-logo-media-pack.js`) to download all logos from S3 and create ZIP archives for backup/distribution
- **Media Pack S3 Uploader**: New script (`tools/upload-media-pack.js`) to extract and upload individual logo files from media packs to S3 (uses `media-pack-test` bucket by default)
- **Archiver Dependency**: Added `archiver` package for ZIP file creation
- **Media Pack Documentation**: Comprehensive README for the logo media pack generator and uploader
- **S3 Pagination Support**: Fixed logo listing to handle large S3 buckets with proper pagination (now finds all 3,149 logos)

### Fixed
- **Airline Flights Header**: Added time window information to drilldown headers (e.g., "Flights for ABC - Airline Name (Last 24 Hours)")
- **Manufacturer Logo Display**: Separated manufacturer name and logo into distinct table columns in airline flights drilldown
- **Table Column Structure**: Fixed missing manufacturer logo column causing display concatenation issues

### Changed
- **Airline Flights Table**: Improved column organization with separate Manufacturer and Manufacturer Logo columns

## [1.1.0] - 2025-11-30

### Added
- **Comprehensive Logo Management System**: Complete airline logo download, preview, and approval workflow
- **Parallel Logo Processing**: Batch processing with 5 concurrent downloads for efficient bulk operations
- **Multi-Source Logo Retrieval**: Support for GitHub repos, stock APIs, and Clearbit domain guessing
- **Enhanced Domain Guessing**: Intelligent domain generation with 10+ variations per airline name
- **Logo Preview and Approval**: Download to local folders for manual review before S3 upload
- **Bulk Logo Operations**: Process entire backlog of 4352 airlines, successfully finding 2099 logos
- **Manufacturer Logo Support**: Extended logo system to support aircraft manufacturers
- **Logo Quality Validation**: Automatic filtering of low-quality or placeholder logos

### Changed
- **README.md**: Updated with logo management features and usage instructions
- **FUNCTIONS_DOCUMENTATION.md**: Added comprehensive documentation for all logo management functions
- **airline_database.json**: Updated with 1711 new logo URLs for previously missing airlines

### Technical Details
- Parallel processing: Promise.all with batches of 5 concurrent downloads
- Domain guessing algorithm: Generates patterns like fly[name], [name]air, [name]airlines.com
- Logo sources: Clearbit API primary, GitHub repos secondary, stock APIs tertiary
- Quality filtering: Rejects logos smaller than 64x64 pixels or with low entropy
- S3 integration: Automatic upload to airline-logos bucket with proper content-type
- Database updates: Automatic logo URL field updates in airline_database.json

### Performance
- Bulk processing: 4352 airlines processed in parallel batches
- Success rate: 48% logo discovery rate (2099 found, 1711 approved)
- Processing time: Significantly reduced with parallel processing vs sequential

### Documentation
- `logo-tools/logo-manager.js`: Complete logo management script with all functions documented
- Logo workflow: Download → Preview → Approve → Upload → Database Update
- Command examples: `node logo-manager.js download 100`, `node logo-manager.js approve ./previews`

## [1.0.2] - 2025-11-28

### Added
- **Cross-Platform Server Scripts**: Added `restart-server.sh` for Linux/Mac and improved `restart-server.ps1` for Windows
- **Linux Production Setup**: Created `aircraft-dashboard.service` systemd unit file with security hardening
- **Comprehensive Linux Documentation**: Added `LINUX_SETUP.md` with complete installation and deployment guide
- **Docker Support**: Full Docker and docker-compose examples in LINUX_SETUP.md
- **MinIO Documentation**: Added `MINIO_SETUP.md` with complete installation for all platforms
- **Automatic Bucket Creation**: Node server now auto-creates S3 buckets on startup (matching aircraft-tracker.py)
- **npm Run Scripts**: Added `npm run restart:windows` and `npm run restart:unix` for easy server restart

### Changed
- **README.md**: Updated with platform-specific installation guidance and MinIO quick start
- **restart-server.ps1**: Now uses dynamic project directory instead of hardcoded path
- **Cross-Platform Ready**: Both Node server and aircraft-tracker.py are fully cross-platform compatible
- **Bucket Management**: Both server and tracker verify and create required S3 buckets on startup

### Technical Details
- Server bucket creation: `ensureBucketsExist()` checks/creates `aircraft-data` and `aircraft-data-new`
- Uses AWS SDK `HeadBucketCommand` and `CreateBucketCommand`
- Server exits with error if bucket creation fails (fail-fast approach)
- Aircraft tracker creates tracker-specific buckets: `output-kmls`, `flighturls`, `piaware-reception-data`, `icao-hex-cache`
- Platform detection via `platform.system()` in Python, PowerShell and Bash for Node

### Documentation
- `CROSSPLATFORM_SUMMARY.md`: Overview of cross-platform implementation
- `AIRCRAFT_TRACKER.md`: Comprehensive Python tracker documentation
- `LINUX_SETUP.md`: Complete Linux/Mac setup with systemd and Docker
- `MINIO_SETUP.md`: MinIO installation for Windows, Linux, macOS (standalone and Docker)

### Infrastructure
- Windows: Systemd service concept adapted as Windows Scheduled Task
- Linux: Full systemd integration with resource limits and logging
- macOS: Homebrew installation and LaunchAgent auto-start
- Docker: Complete docker-compose configuration for full stack

## [1.0.1] - 2025-11-28

### Added
- **Aircraft Type Display**: Type field now displays in Flights table and Airlines drill-down
- **Type Extraction**: Enhanced extraction logic to read `aircraft_type` field from S3 position records
- **Last Seen Enhancement**: Airlines with active flights now show "Now" (0 seconds) in Last Seen column
- **Active Airline Detection**: Backend checks active flights and updates airline Last Seen timestamps to current time
- **Time Range Controls**: Position graph now respects datetime controls for custom time ranges
- **Position API Time Range**: `/api/position-timeseries-live` endpoint supports `startTime` and `endTime` parameters

### Changed
- **Airline Stats Sorting**: Last Seen column now properly sorts chronologically with data-sort-value attributes
- **Type Data Persistence**: Flight type field now saved to S3 flight files for persistence
- **Error Logging**: NoSuchKey errors suppressed for expected cases (missing hourly stats files)
- **N-Number Filtering**: Callsigns starting with 'N' excluded from airline code extraction (tail numbers)
- **Configuration Centralization**: All UI defaults moved to config.js with `/api/config` endpoint

### Fixed
- **Type Field Missing**: Resolved issue where aircraft type was blank for all flights
- **Reception Page Display**: Fixed display issues with altitude binning (now 5000-foot bins)
- **Airline Table Sorting**: Last Seen column now sorts correctly by timestamp instead of text
- **Position Graph Data Source**: Fixed switching between memory/cache/S3 data sources
- **Cache Population**: Fixed S3 data structure parsing to extract {aircraft: [...]} correctly

### Technical Details
- Type extraction checks: `r.aircraft_type || r.t || r.type || r.Type`
- Airlines with active flights get `lastSeen = Date.now()` for "Now" display
- Position time range: Frontend passes startTime/endTime to backend API
- Flight type saved in `saveFlightsToS3()` function mapping
- NoSuchKey errors only logged for non-expected cases

### Data Quality
- S3 position records: 100% have `aircraft_type` field (verified via diagnostic)
- 8+ unique aircraft types tracked (B738, FA50, E75L, B772, A321, B38M, P28A, etc.)
- ~80% show N/A due to type database lookup misses (normal for unregistered/military aircraft)

## [1.0.0] - 2025-11-27
## [1.0.3] - 2025-11-28

### Added
- **Aircraft Types Database**: Added `aircraft_types.json` (123 curated types) with Manufacturer, Model, BodyType and engines metadata.
- **UI Enrichments**: Added Manufacturer and Body Type fields to Live, Flights, Positions, and Squawk dashboard views; Flights saved to S3 now include `manufacturer`, `bodyType`, and `aircraft_model` fields.
- **API Enhancements**: `/api/cache-status` includes `typeDatabase` metadata; `/api/flights` and `/api/squawk-transitions` now include `manufacturer` and `bodyType`; `/api/position-timeseries-live` includes optional `manufacturers` counts per time bucket.

### Changed
- Updated `README.md`, `API.md`, `FUNCTIONS_DOCUMENTATION.md`, and `AIRCRAFT_DATABASE.md` to document the new types database and fields.


### Initial Release
- Live aircraft tracking dashboard
- Position caching (7-day retention)
- S3 data storage and retrieval
- Multiple data visualizations (heatmap, reception, squawk transitions)
- Airline and flight statistics
- Real-time WebSocket updates
- Background aggregation jobs
## [2.2.1] - 2025-12-09

### Added
- **Spinner & Loading UX**: Added spinner elements and global helpers to show a central loading spinner for tabs while data loads and to stamp a "last lookup" timestamp once a fetch completes (see `public/app.js` and `public/style.css`).
- **Auto-refresh on Custom Time Window Exit**: The Flights tab now refreshes automatically when users exit a custom time range (removing a manual refresh button) and timescale selections are persisted in localStorage (`positionsTimescale`).
- **Heatmap Overlay Persistence**: Implemented deterministic overlay readiness events and layer reuse for the Leaflet heatmap; overlay labels and localStorage persistence are more resilient and testable (`leafletHeatmapSettings`).
- **Headless Test Improvements**: Increased the default timeout for Puppeteer scripts to 120s and replaced brittle hard-sleeps with explicit, deterministic waits (e.g., `waitForSelector`, `waitForFunction`) across tools in `tools/`.

### Changed
- **Test Runner Behavior**: Tests that are flaky or too slow for CI (heatmap-layer persistence and positions-timescale persistence) are now optional/skip-able via environment flags: `SKIP_OVERLAY_PERSISTENCE`, `SKIP_PERSISTENCE_TESTS`, and `SKIP_POSITIONS_TIMESCALE_PERSISTENCE`.
- **Consistency & Determinism**: Centralized the global custom time-range listener and consolidated spinner handling into `showSpinnerForTab/hideSpinnerForTab` in `public/app.js` so all tabs use a consistent refresh UX.

### Technical Details
- Files changed: `public/app.js`, `public/loadHeatmap.js`, `public/style.css`, `public/heatmap-leaflet.html`, `tools/*` (Puppeteer tools and test runner), and added several new Jest tests for persistence and spinner UI.
- LocalStorage keys: `positionsTimescale`, `leafletHeatmapSettings`, and `airlineDB-v1` relevant for persistence and test verification.
- New environment variables for CI: `SKIP_OVERLAY_PERSISTENCE`, `SKIP_PERSISTENCE_TESTS`, `SKIP_POSITIONS_TIMESCALE_PERSISTENCE`.
\n## [0.5.0] - 2025-12-09\n\n### Added\n- Initial release under the new irsquawk name. Includes all prior fixes and test harness improvements.\n\n### Changed\n- Repository renamed and package bumped to irsquawk@0.5.0.\n\n### Migration\n- Wiki content migrated into migration/wiki/. PRs/Issues imported as Issues for triage.\n
