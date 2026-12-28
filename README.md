# AirSquawk — Real-time Flight Intelligence for PiAware

Turn raw ADS‑B feeds from a PiAware receiver into actionable, real-time flight intelligence. AirSquawk provides live tracking, fleet and airline analytics, historical playback, and reception analysis—on-premise or in the cloud—making it ideal for hobbyists, operators, small airports, and engineers who need reliable, low-latency situational awareness and flexible analytics.

Why it matters:
- Real-time situational awareness: See live aircraft positions and telemetry with minimal latency.
- **FAA Flight Plan & SID/STAR Visibility**: Integrating live FAA SWIM FDPS flight plans gives much greater visibility into active SIDs (Standard Instrument Departures), STARs (Standard Terminal Arrival Routes), airways, and route amendments—details raw ADS‑B broadcasts do not include.
- **Comprehensive Aircraft Intelligence**: Automatic enrichment with aircraft types, registrations, and airline data from 236K+ aircraft database.
- Deep analytics: Track flights, squawk transitions, and aggregate per-airline statistics.
- Secure & private: Run fully on-premise with S3-compatible storage (SeaweedFS or MinIO) for archival and controlled data retention.
- Extensible & open source: Integrate with PiAware and customize the data pipeline to meet your needs.

📖 **[User guide with screenshots](https://christopherwhull.github.io/airsquawk/docs/guide/)** ([source](docs/guide/index.html)): every page, the simulator, diverts and international routes.

---

Important Note as of March 1 2026. -

The author does not authorize this software to be download, ran, consumed, updated, compiled in the states of California, New York, Colorado, or Illinoise because current law or purposed legistaltion is unclear on age verfication.  Any other state that requires OS age or user age entry is also not allowed for usage.  If you are under the age of 18 and using ADSB station monitoring software for tracking aircraft movements in the national airspace, I support your learning, I had to do this with a VHF radio and a paper map back in the day.     This application only shares the location of a PiAware Reciever to other coponets an signls clearly aviable to all age groups.    Any export of data is at the users request and matches other ADSB station and logging and tracking software.   The opperator of all aircraft is the ultimate desision maker on the data presented. 



> Getting started (2 minutes)
>
> 1) Clone the repo and install dependencies
>
```bash
git clone https://github.com/christopherwhull/airsquawk.git
cd airsquawk
npm install
```
>
> 2) Configure a PiAware endpoint in `config.json`
>
> 3) Start the server
>
> ```bash
> npm start
> ```
>
> You’ll have a working local dashboard at http://localhost:3002 — see all tabs including Cache Status, Live, Heatmap, and more for comprehensive flight data and analytics.

---

## Requirements

- **PiAware Server** - Running and accessible on your local network (provides ADS-B data)
- **Node.js** - Version 14 or higher (automated installer: `python tools/install-nodejs.py` — installs the latest LTS per-user, no admin rights needed)
- **S3-Compatible Object Storage** - For historical data storage and caching. Use SeaweedFS, MinIO, or another compatible service. SeaweedFS has an automated installer (`npm run install:s3`); see [SeaweedFS setup](SEAWEEDFS_SETUP.md) or [MinIO setup](MINIO_SETUP.md).
- **Python 3.x** - Optional, for utility scripts and data analysis

## Project Structure

- **`server.js`** - Main Node.js web server
- **`config.json`** - Centralized configuration file
- **`api-routes.js`** - API endpoint definitions
- **`tools/`** - Utility scripts for data analysis, testing, and maintenance (see `tools/README.md`)
 - **`docs/leaflet-test-plan.md`** - The Leaflet heatmap Puppeteer test plan and artifacts documentation (see `docs/leaflet-test-plan.md`)
- **`logo-tools/`** - Logo management and download utilities
- **`public/`** - Static web assets (HTML, CSS, JavaScript)
- **`runtime/`** - Generated files and logs (created at runtime)

## Features

- **Live Aircraft Tracking** - Real-time display of aircraft positions from PiAware
- **Position History** - 7-day rolling cache with 24-hour in-memory history
- **Flight Statistics** - Track completed and active flights
- **Airline Analytics** - Statistics by airline with drill-down capabilities
- **Aircraft Types & Metadata** - Enriched aircraft data showing Manufacturer and Body Type across Live, Flights, Positions and Squawk views
- **Logo Management System** - Comprehensive airline and manufacturer logo download, preview, and approval workflow with parallel processing
- **Reception Analysis** - Visualize reception range by bearing and altitude
- **Squawk Transitions** - Monitor squawk code changes
- **Heatmap Visualization** - Geographic density of aircraft positions with color-coded icons by vertical rate and enhanced popups (including the current squawk code). Icons are chosen by aircraft type; private light aircraft (singles, piston twins, small turboprops) use the Cessna icon, while the same types in airline service (a named airline, or an airline-style callsign such as `FDX4082`) use the small-twin icon
- **S3 Data Persistence** - Automatic archival of historical data
- **FS Live Map** - A separate local page for Microsoft Flight Simulator 2020 (`python tools/fs_web.py`, http://localhost:8765). It shows your World Map flight plan with GPS progress, every aircraft, helicopter, boat and ground vehicle the sim reports within about 108 nm, destination lines, ILS feathers on runways in use, and wind barbs with decoded METARs, over the same base maps and FAA charts as heatmap v2. It also shows the flight computer's plan when it differs from the filed one, a Load arrival box (approach, STAR and transitions from a Little Navmap database, loaded into the sim), the autopilot modes and settings, 5-minute graphs of speed, course, vertical speed and throttle, and FAA routes for AI flights that match real ones. See [docs/FS_LIVE_MAP.md](docs/FS_LIVE_MAP.md)
- **FAA SWIM FDPS Flight Plan & SID/STAR Integration** - Pairs live traffic with filed FAA flight plans so SIDs, STARs, transitions, and en-route airways have much greater visibility than ADS‑B positions alone. Routes are expanded into full waypoint lists using FAA CIFP data (with a worldwide Little Navmap fallback) across the Aircraft Tracker, Flight Plan Lookup, FS Live Map, and the FDPS Surge & Anomaly Radar
- **FDPS Live Surge & Anomaly Radar** - A standalone local dashboard for live FAA SWIM FDPS flight plan diffs (`npm run fdps:trends` / `python -X utf8 tools/fdps_trends.py`, http://localhost:8766). Tracks diversions, reroutes (with inline route diffs), cancellations, and emergency squawks (`7500`/`7600`/`7700`) in the anomaly feed; enriches airport, ARTCC/center, and airline names; highlights the **Most Common Flight Plan Fixes** (with `Top Fix` KPI), **Cancellations by Airline**, aligned single-column live Departure/Arrival/Operator/Center rankings, a separate **Altitude Changes (`≥ 4,000 ft`)** table, and 5-minute airport/ARTCC activity surges vs. a 30-minute baseline. See [docs/FDPS_TRENDS.md](docs/FDPS_TRENDS.md)

## AI Assistant

This repo is AI-friendly. Use GitHub Copilot (GPT-5) in VS Code to help with coding, tests, and release tasks.

- Start with a clear request, include file paths and expected outcomes
- Prefer small, reviewable changes; ask for a plan on multi-step work
- The AI can run tests and S3 diagnostics and will report results

See `docs/AI_HELPER.md` for collaboration tips, commands, and release steps.

## Code Update Workflow

When updating the server with new code, follow these steps to ensure a smooth transition:

1. **Pull the latest code:**
   ```bash
   git pull
   ```
2. **Install any new dependencies:**
   ```bash
   npm install
   ```
3. **Run the test suite to ensure everything is working as expected:**
   ```bash
   npm run test:all
   ```
4. **Restart the server:**
   - **For local development:**
     ```bash
     npm run restart:node
     ```
   - **For production (using PM2):**
     ```bash
     npm run restart:pm2
     ```
   - **On Unix-like systems (if not using PM2):**
     ```bash
     bash restart-server.sh
     ```

**Service Manager (Python)**

- **Purpose:** A small cross-platform Python helper is provided to start/stop/restart the local Node services used for development (main server, GeoTIFF server, tile proxy). It creates PID and log files under `runtime/` and can wait for health endpoints.
- **Commands (from project root):**
   - `python tools/manage_services.py start` — start all services in the background
   - `python tools/manage_services.py stop` — stop running services
   - `python tools/manage_services.py restart` — restart services
   - `python tools/manage_services.py status` — show PID and health status
- **npm wrappers:** the project exposes convenient npm scripts that call the Python manager:
   - `npm run services:start`
   - `npm run services:stop`
   - `npm run services:restart`
   - `npm run services:status`
- **Notes:**
   - This helper is intended for local development and convenience only. For production use a proper process manager (`systemd`, `pm2`, containers, etc.).
   
   **MinIO safety:**

   - The service manager will not manage a service named `minio` by default to avoid
     accidentally starting or stopping a system-wide MinIO instance which may be used
     by other tooling on your machine. To manage MinIO explicitly pass the
     `--force-minio` flag (or the deprecated `--manage-minio` alias). See
     `tools/README.md` for details and examples.

## Installation

### Quick Start (All Platforms)

1. Clone the repository:
```bash
git clone https://github.com/christopherwhull/airsquawk.git
cd airsquawk
```

2. Install the runtimes and choose an S3-compatible server:
```bash
# Node.js LTS (skip if node >= 14 is already installed)
python tools/install-nodejs.py

# Optional: install SeaweedFS if you are not using an existing S3 server.
# See SEAWEEDFS_SETUP.md for platform-specific service requirements.
python tools/install-s3-server.py
```

You can use an existing MinIO server instead; see [MinIO setup](MINIO_SETUP.md).

3. Install dependencies:
```bash
npm install
```

4. Download the OpenSky aircraft database (~90 MB, enables registration/type lookups):
```bash
npm run download:opensky
```

5. No receiver? Start the PiAware simulator. It provides a subset of the dump1090-fa
   JSON interface and simulates airline and light-aircraft traffic, including
   international routes and simplified ATC sequencing. It reports every simulated
   aircraft, with no receiver range limit:
```bash
npm run start:piaware-sim
# Set dataSource.piAwareUrl in config.json to:
#   http://localhost:8080/data/aircraft.json
```
   What it simulates:
   - **Light aircraft (VFR, squawk 1200)** fly 70–160 nm trips at 95–125 kt. Each
     is assigned a cruising altitude in 1,000-ft increments plus 500 ft, up to
     17,500 ft, at or above the minimum safe altitude. They climb at 700 ft/min and descend at
     500 ft/min. Altitudes don't follow the direction-of-flight rule. For destinations
     with STAR data, 20% transition to IFR en route and receive a STAR. At STAR entry,
     5% of those flights cancel IFR, squawk 1200, and fly directly to an assigned
     open runway. If no runway is available, cancellation waits for one.
   - **Airliners (IFR)** fly 300–3,000 nm trips on their airline's network at FL280–FL400
     (even thousands, picked at random whatever the direction), climbing at
     2,000 ft/min and descending at 1,500 ft/min. IFR altitude assignments use
     whole thousands of feet.
   - **Squawk codes**: every IFR aircraft gets its own discrete code; reserved codes
     (1200, 7500, 7600, 7700, 0000, 7777 and others) are not assigned as ordinary
     codes. Once per simulated hour, an eligible IFR flight briefly squawks 7500
     (unlawful interference), 7600 (lost communications), or 7700 (general
     emergency). After one simulated minute it receives a different available
     discrete code; if none is available, its previous code is restored.
     To simulate an ATC-directed reassignment for an airborne IFR flight, send
     `POST http://localhost:8080/data/squawk/<hex>` with JSON `{}`. The simulator
     chooses another available discrete code and logs a `squawk_change` event.
     For simulated transition data, a flight also gets a new code when it passes
     its final SID fix and its first STAR fix. These automatic changes are a
     simulator convention, not an FAA requirement. Simulated IFR assignments are
     globally unique, not modeled on facility code allocations; VFR aircraft share
     1200.
   - **ATC**: IFR arrivals are sequenced 90 s apart onto ILS approaches, slowed or held
     when early, and go around when the runway is busy. Departures wait for a clear
     runway. You can close and reopen runways and open or stop approaches while the sim
     runs, at `/insert-flights` or through `POST /api/sim/runways`, and insert arriving
     or departing flights. See [docs/SIM_ATC.md](docs/SIM_ATC.md) for the full rules.
   - **Canada**: ten major Canadian airports, with generated SIDs and STARs. These are
     made up for the simulation, not the published procedures.

   The sim is a simplification built to exercise the dashboard, not a model of real
   ATC. [docs/SIM_VS_NAS.md](docs/SIM_VS_NAS.md) lists how it differs from real
   airspace operations and documents its PiAware compatibility, limitations and
   simulator-only extensions. It is not a full PiAware replacement.

   Options (`python tools/piaware-simulator.py --help`):

   | Option | Default | Meaning |
   |---|---|---|
   | `--vfr-per-minute` / `--ifr-per-minute` | 50 / 10 | New flights per minute (or `--vfr-per-hour` / `--ifr-per-hour`). 0 stops new flights |
   | `--max-vfr` / `--max-ifr` / `--max-flights` | none | Caps on flights at once |
   | `--speed` | 1 | Run the sim clock this many times faster, with the same 1 s steps (see [docs/SIM_ATC.md](docs/SIM_ATC.md#running-faster)) |
   | `--interval` | 1.0 | Simulation step, in seconds |
   | `--flush` | off | Start with empty skies instead of the saved state |
   | `--lat` / `--lon` | 41.57 / -86.73 | Simulated receiver location |
   | `--port` | 8080 | HTTP port |
   | `--verbose` | off | Log every HTTP request |

   A real receiver reaches about 250 miles, so with the defaults the dashboard's range
   and coverage statistics reflect the simulator, not real-world reception.

   **Start everything at once:** `npm run start:all` (or double-click `start-all.cmd`
   on Windows) starts SeaweedFS, the simulator, the tile proxy, the GeoTIFF server and
   the dashboard in order, waits for each to come up, and opens the dashboard. Use
   `npm run start:all:receiver` to use your real receiver instead of the simulator.
   Services that are already running are left alone; Ctrl+C stops the ones it started.
   Each service logs to `runtime/logs/<name>.log`. More options:
   `python tools/start-all.py --help` (for example `--no-geotiff`, `--no-browser`, or
   `--sim-args "--aircraft 100 --radius-mi 200"`).

6. Build the IFR route database and SID/STAR procedures (required for IFR simulation):

   The simulator needs two data files — `tools/ifr-routes.json` (RNAV direct routes
   between 102 major airports) and `tools/sids-stars.json` (SID/STAR procedures parsed
   from the FAA CIFP ARINC 424 dataset). Build them with:

```bash
python tools/build-airways-db.py
```

   This downloads the current FAA CIFP cycle (~35 MB, cached as `tools/CIFP_*.zip`),
   parses 32,900+ waypoints and 1,400+ airways, samples great-circle RNAV routes for
   9,248 airport pairs, and extracts 1,373 SIDs and 1,438 STARs. Takes ~2 minutes on
   first run; subsequent runs reuse the cached CIFP zip and finish in ~30 seconds.

   | Output file | Contents |
   |---|---|
   | `tools/ifr-routes.json` | 9,248 RNAV direct routes with named waypoints |
   | `tools/sids-stars.json` | SID/STAR procedures with common-route waypoints |

   Options:
   - `--no-download` — reuse an existing CIFP zip (skip the FAA download)
   - `--cifp <path>` — use a local CIFP zip instead of downloading

   Re-run after each 28-day FAA CIFP cycle to pick up procedure amendments.

7. Configure settings — recommended

The Node server reads its settings from `config.json`. Create it from the
example template:

```bash
cp config.example.json config.json
# Edit config.json to add S3 credentials and any environment-specific values
```

If you are migrating an existing `config.js` or prefer to programmatically export one, use the helper scripts in `tools/`:

```bash
# Export a JSON file from config.js (if you still have it in repo):
node tools/export-config-json.js

# Generate a masked example from config.json (useful for creating shareable example):
node tools/generate-config-example.js
```

Notes:
- Restart the server after changing `config.json`.
- Never commit production secrets to the repository.

4. Start the server:

**Option 1: Using npm (single terminal)**
```bash
npm start
```

**Option 2: Using Python script (separate windows)**
```bash
python start_servers.py
```
This starts both the API server (port 3002) and tile proxy server (port 3004) in separate console windows for better log visibility.

5. Access the dashboard:
```
http://localhost:3002
```

### Platform-Specific Setup

**Windows:**
- Use `restart-server.sh` script for easy restart
- Run: `npm run restart:windows`
- See embedded restart instructions in the script

**Linux/Mac:**
- Follow [LINUX_SETUP.md](LINUX_SETUP.md) for comprehensive setup guide
- Includes systemd service, Docker, and manual startup options
- Run: `npm run restart:unix` or `bash restart-server.sh`
- For production, use systemd service: `sudo systemctl start airsquawk`

## Configuration

All configuration is centralized in `config.json`. Both Node.js server and Python utility scripts read from this single source.

### Quick Configuration

Use the interactive config helper (recommended):
```powershell
python tools/config_helper.py
```

Or edit `config.json` directly to customize:

- **Data Source**: one of four modes (see below)
- **S3 Storage**: SeaweedFS, MinIO, or another S3-compatible endpoint and credentials
- **Server Port**: Default 3002
- **Buckets**: Read (historical) and write (current) bucket names
- **Update Intervals**: Data fetch and cache refresh rates
- **UI Settings**: Time ranges, graph settings, reception parameters

The Node server reads these settings from `config.json`; changes require a restart.

AirSquawk runs in one of four data source modes. The first three are the main supported ones:

| Mode | `dataSource.provider` | Feed |
|------|-----------------------|------|
| PiAware receiver | `piaware` | `piAwareUrl` points at a PiAware/dump1090 `aircraft.json` (one receiver) |
| Simulator | `piaware` | `piAwareUrl` points at `tools/piaware-simulator.py` on `localhost:8080`; pages show the SIMULATED DATA banner |
| FAA SWIM FDPS | `fdps` | FDPS positions and flight plans from the FDPS relay |
| adsb.lol (secondary) | `adsblol` | The adsb.lol point API around `receiverLat`/`receiverLon` |

To switch the live datasource, use:

```bash
npm run configure:data-source -- piaware --url http://localhost:8080/data/aircraft.json
npm run configure:data-source -- adsblol --lat 37.005491 --lon -86.688816 --radius-nm 250
npm run configure:data-source -- fdps --lat 41.6106 --lon -86.7225 --radius-nm 250
```

`fdps` shows FAA SWIM FDPS radar positions (with their flight plans) as the live source. Because
it pairs traffic with filed FAA flight plans, **SIDs, STARs, transitions, and live route
amendments have much greater visibility** than raw ADS‑B position reports alone. It needs
the FDPS relay enabled (`FDPS_ENABLED=true` and the `FDPS_*` credentials in `.env`); see the FAA
FDPS section of [API_DOCUMENTATION.md](API_DOCUMENTATION.md). To draw FDPS routes (waypoints,
SIDs and STARs), download the current CIFP cycle from the
[FAA CIFP page](https://www.faa.gov/air_traffic/flight_info/aeronav/digital_products/cifp/) and save
the zip in `tools/` as `CIFP_YYMMDD.zip`; the server builds its route index from it and switches to
a newer cycle on its effective date. Keep the CIFP and `runtime/nas-navdb.json` local.
`--radius-nm 0` shows the whole FDPS feed (about 500 aircraft at a time). FDPS squawks are the
ATC-assigned codes from flight plan messages (position reports carry none), and in this mode the
Squawk page shows live transitions only. Pages hide the SIMULATED DATA banner whenever the source
is not the simulator (`GET /api/data-source`).

Sample footprint with the whole FDPS feed (`--radius-nm 0`, about 490 aircraft), measured on
Windows 11 on 2026-12-13:

| Process | Memory in use (working set) | Private memory | CPU time so far |
|---|---|---|---|
| `server.js` (dashboard) | 2,195 MB | 2,326 MB | ~11.7 h |
| `tools/fdps-relay.js` | 395 MB | 458 MB | ~2.5 h |
| `tile-proxy-server.js` | 9 MB | 81 MB | 17 s |
| **Total** | **~2.6 GB** | ~2.9 GB | |

`node_modules` takes 232 MB on disk. Allow about 3 GB of RAM for the Node processes in this mode;
a smaller `--radius-nm` uses less.

For a keyed adsb.lol quota, set `ADSBLOL_API_KEY` in the environment or in `.env`
before restarting the Node server. The key is read by `config-loader.js` and is not
stored in `config.json` by the configuration script.

## PiAware Setup

Ensure your PiAware server is:
1. Running and accessible on your network
2. Providing ADS-B data via the JSON API
3. Default URL: `http://piaware.local:8080/data/aircraft.json`

## S3 Storage Setup

Use either [SeaweedFS](SEAWEEDFS_SETUP.md) or [MinIO](MINIO_SETUP.md) as the
S3-compatible object storage server. The SeaweedFS installer is provided for
new installations; existing MinIO deployments can also be used. Review the
MinIO guide's distribution and licensing notes before installing it.

Set `s3.endpoint`, `s3.region`, and `s3.credentials` in `config.json` for
the chosen server, and set `buckets.readBucket` and `buckets.writeBucket` to
the desired bucket names. Both servers typically use port 9000, so configure
different ports if running them on the same host. The Node server and aircraft
tracker can create their buckets on startup.

## Usage

### Tabs

- **Live**: Real-time aircraft currently being tracked
- **Airlines**: Statistics by airline with active flight counts
- **Flights**: Completed and active flight history
- **Positions**: Time series analysis of positions, aircraft, flights, and airlines
- **Squawk**: Squawk code transition tracking
- **Heatmap**: Geographic density visualization
- **Reception**: Range analysis by bearing and altitude

**Console / Unicode**

- The `aircraft-tracker.py` utility prints box-drawing characters for framed output. If your terminal does not use UTF-8, Python may raise a `UnicodeEncodeError`.
- Recommended ways to run with UTF-8 rendering:
   - `python -X utf8 aircraft-tracker.py` — enable Python's UTF-8 mode
   - In PowerShell: `chcp 65001` then `python aircraft-tracker.py`
   - Or set the environment for the session: ``$env:PYTHONIOENCODING='utf-8'`` then run the script
- The script also supports a strict flag: `python aircraft-tracker.py --utf8-strict` — in strict mode the script will exit if the console cannot be configured for UTF-8. The default behavior is tolerant: unsupported characters are replaced so the script does not crash.
- **Cache**: Position cache status and statistics

### Time Controls

Most tabs include time range controls:
- Quick buttons: 1h, 6h, 24h, 7d, 31d
- Custom datetime range selection
- Automatic refresh when end time is near current time

### Data Sources

Position statistics can switch between:
- **Memory**: Last 24 hours of in-memory data
- **Cache**: 7-day rolling cache
- **S3**: Historical data from MinIO/S3 storage

## API Endpoints

For comprehensive API documentation, see [`API_DOCUMENTATION.md`](API_DOCUMENTATION.md).

### Core Endpoints
- `/api/positions` - Live aircraft positions
- `/api/heatmap-data` - Geographic density grid (1nm resolution)
- `/api/aircraft/:icao24` - Individual aircraft details
- `/api/aircraft/batch` - Bulk aircraft enrichment
- `/api/airlines` - Airline database
- `/api/v2logos/:code` - Logo serving

### Analytics Endpoints
- `/api/airline-stats` - Airline statistics
- `/api/flights` - Flight data
- `/api/squawk-transitions` - Squawk code changes
- `/api/reception-range` - Reception range analysis

### System Endpoints
- `/api/health` - System health status
- `/api/cache-status` - Cache statistics
- `/api/server-status` - Server performance metrics
- `/api/config` - UI configuration

## Testing & Validation

AirSquawk includes a comprehensive multi-layer test suite that validates all system components:

### Test Suite Overview
```bash
npm run test:all  # Run complete test suite
```

**Test Categories:**
- **Jest Unit Tests** (42 tests) - Core server functionality and API routes
- **API Integration Tests** - Track API, Squawk API, Logo Server, Time Windows
- **Python Integration Tests** (4 tests) - Backend processing and utilities
- **Asset Validation Tests** - SVG aircraft icons and logo completeness
- **Performance Tests** - Response times and data processing validation

### Individual Test Components
```bash
# Core functionality
npm test                           # Jest unit tests
node tools/test-track-api.js       # Aircraft lookup API
node tools/test-squawk-api.js      # Squawk transitions API
node tools/test-logo-server.js     # Airline logo serving
node tools/test-svg-icons.js       # Aircraft icon validation
node tools/test-timewindow-api.js  # Time window functionality
node tools/test-positions-per-hour.js # Position analytics

# Python backend
python tools/test_all.py           # Python integration tests
python tools/test_endpoints.py     # API endpoint validation
```

### Test Results Summary
- ✅ **Jest Tests:** 42/42 passed (core functionality)
- ✅ **API Tests:** 6/6 passed (Track, Squawk, Logo, Time Window, Positions, SVG Icons)
- ✅ **Python Tests:** 4/4 passed (backend integration)
- ✅ **Endpoint Tests:** 5/5 passed (API accessibility)
- ✅ **Asset Tests:** 100% coverage (all icons and logos validated)

### Continuous Integration
The test suite is designed for CI/CD pipelines and provides:
- Fast execution (~8 seconds total)
- Comprehensive coverage of all system components
- Detailed reporting with performance metrics
- Automated validation of data integrity and API functionality

### Clean Slate Testing

For testing that requires a clean data environment while preserving existing data:

```bash
npm run test:clean-slate  # Backup → Test → Restore (recommended)
```

This automatically:
1. **Backs up** all existing bucket data to `runtime/bucket-backups/`
2. **Runs** the complete test suite
3. **Restores** the backup to original state

### Manual Backup Operations

```bash
# Backup current bucket data
npm run backup-buckets

# Check backup status
npm run backup-status

# Restore from latest backup
npm run restore-buckets

# Clean up backup files
npm run clean-backups
```

## Background Jobs

The server runs several background processes:

- **Aircraft Data Logging**: Save position data to S3 every 1 minute
- **Flight Building**: Reconstruct flights from position data every 5 minutes
- **Aggregated Stats**: Save hourly statistics every 5 minutes
- **Cache Refresh**: Update position cache every 5 minutes
- **Hourly Rollups**: Aggregate position data into hourly files

## Python Utility Scripts

Several Python scripts are included for data analysis and diagnostics:

- `tools/count_squawk_transitions_by_hour.py` - Analyze squawk transitions by hour
- `tools/count_squawk_1200.py` - Count VFR (1200) squawk codes
- `tools/count_squawk_7days.py` - 7-day squawk transition analysis
- `tools/count_squawk_7days_detailed.py` - Detailed squawk statistics

All Python scripts use `tools/config_reader.py` to read configuration from `config.json`.

## Logo Management

The dashboard includes a comprehensive logo management system for airlines and aircraft manufacturers. Logos enhance the visual experience across all dashboard views.

### Features

- **Multi-Source Logo Retrieval**: Downloads from Clearbit API, GitHub repositories, and stock photo services
- **Intelligent Domain Guessing**: Generates 10+ domain variations per company name (e.g., fly[name], [name]air, [name]airlines.com)
- **Parallel Processing**: Batch downloads with 5 concurrent connections for efficient bulk operations
- **Quality Filtering**: Automatic rejection of low-quality or placeholder logos
- **Preview and Approval**: Download to local folders for manual review before S3 upload
- **Manufacturer Support**: Separate handling for aircraft manufacturers vs airlines

### Usage

**Download logos for preview:**
```bash
# Download 100 missing logos
node logo-tools/logo-manager.js download 100

# Download all missing logos (parallel processing)
node logo-tools/logo-manager.js download all
```

**Approve and upload logos:**
```bash
# Approve logos from preview folder
node logo-tools/logo-manager.js approve ./airline-logo-previews
```

**Check coverage:**
```bash
# Generate logo coverage report
node logo-tools/logo-manager.js report
```

### Logo Sources

1. **Clearbit API** (Primary): Domain-based logo lookup with intelligent guessing
2. **GitHub Repositories**: Open-source aviation logo collections
3. **Stock APIs**: Commercial stock photo services as fallback

### Storage

Logos are stored in the read bucket in S3 (defaults shown, configurable via `config.json`):
- `aircraft-data/logos/` — Airline and manufacturer logos (e.g., `logos/AAL.png`, `logos/CESSNA.png`)
- `aircraft-data/manufacturer-logos/` — Optional prefix (currently unused in this setup)

API access paths:
- `GET /api/v1logos/:code` — Serves `logos/:code.(png|svg)` from S3
- `GET /api/v2logos/:code` — Alternate handler (same storage); some DB entries reference this path

Examples:
- Airline: `/api/v1logos/AAL` → `logos/AAL.png`
- Manufacturer: `/api/v1logos/CESSNA` → `logos/CESSNA.png`

All logos are publicly accessible and automatically linked in the airline database.

## Logo Maintenance Scripts

The repository includes a comprehensive set of maintenance scripts for managing airline and manufacturer logos:

### Core Logo Management
- **`logo-tools/logo-manager.js`** - Main logo management tool with parallel processing
  - Downloads logos from multiple sources (Clearbit, GitHub, stock APIs)
  - Bulk operations for logo approval and S3 upload
  - Manufacturer logo support

### Analysis Scripts
- **`check_airline_stocks.js`** - Identifies airlines with stock tickers missing logos
- **`find_airlines_without_logos.js`** - Analyzes current logo coverage across all airlines

### Processing Scripts
- **`process-airlines.js`** - Processes raw airline data into structured database format
- **`build_aircraft_types_db.js`** - Builds aircraft type database from source files

### Upload Utilities
- **`upload-airline-db.js`** - Uploads airline database to S3
- **`upload-to-s3.js`** - General S3 upload utility
- **`upload-types.js`** - Uploads aircraft types database to S3

### Server Management
- **`tools/restart_server.bat`** - Windows batch script for server restart operations

### Usage Examples

```bash
# Check for airlines missing logos
node tools/check_airline_stocks.js

# Find all airlines without logos
node tools/find_airlines_without_logos.js

# Process airline data
node tools/process-airlines.js

# Upload databases to S3
node tools/upload-airline-db.js
node tools/upload-types.js
```

All logo maintenance scripts are now included in the git repository for version control and collaboration.

## Data Storage

### S3 Bucket Structure

```
aircraft-data-new/ (write bucket - current data)
├── data/
│   ├── piaware_aircraft_log_*.json    # Minute-by-minute position records
│   └── hourly/
│       └── positions_*.json           # Hourly position aggregates
├── flights/
│   ├── hourly/
│   │   └── flights_*.json            # Hourly flight records
│   └── daily/
│       └── flights_*.json            # Daily flight records
└── aggregated/
    └── hourly_stats_*.json           # Hourly aggregated statistics

aircraft-data/ (read bucket - historical data)
└── data/
    └── piaware_aircraft_log_*.json    # Historical position records
```

For an optional preview-first, 31-day cleanup of minute logs, see
[aircraft log retention](SEAWEEDFS_SETUP.md#optional-aircraft-log-retention).

### Media Packs

**Media packs** are compressed ZIP archives containing all the visual and reference data needed for the AirSquawk system. They serve as complete, self-contained data packages for distribution and deployment.

#### What's Included in a Media Pack

- **Logo Collection**: All airline and manufacturer logos (PNG, SVG formats) organized in a `logos/` directory
- **Aircraft Types Database**: `aircraft_types.json` containing manufacturer/model mappings for aircraft identification
- **Metadata File**: JSON file with pack details, file counts, sizes, and generation timestamp

#### Media Pack Structure

```
airsquawk-logos-YYYY-MM-DDTHH-MM-SS.zip
├── logos/
│   ├── AAL.png          # American Airlines logo
│   ├── DAL.svg          # Delta Airlines logo
│   ├── CESSNA.png       # Cessna manufacturer logo
│   └── ...              # 3000+ logo files
├── aircraft_types.json  # Aircraft type database
└── metadata.json        # Pack information and statistics
```

#### Purpose and Benefits

- **Complete Data Distribution**: Single file contains all logos and reference data
- **Version Control**: Timestamped packs track data versions and updates
- **Efficient Storage**: Compressed format reduces bandwidth and storage costs
- **S3 Integration**: Individual files can be extracted and uploaded to S3 for direct serving
- **Backup & Recovery**: Complete data snapshots for system restoration

#### Media Pack Workflow

1. **Generation**: `tools/create-logo-media-pack.js` downloads logos from S3 and creates ZIP archive
2. **Distribution**: ZIP file committed to git repository for version control
3. **Deployment**: `tools/upload-media-pack.js` extracts and uploads individual files to S3
4. **Serving**: Logos served directly from S3 via CDN or direct URLs

#### Tools

- **`tools/create-logo-media-pack.js`**: Generate new media pack from S3 logo collection
- **`tools/upload-media-pack.js`**: Extract and upload individual files to S3
- **`tools/upload-media-pack.README.md`**: Detailed usage documentation

#### Example Usage

```bash
# Generate new media pack
node tools/create-logo-media-pack.js

# Upload to S3 (dry run first)
DRY_RUN=1 node tools/upload-media-pack.js
node tools/upload-media-pack.js
```

Media packs ensure consistent, complete data distribution across deployments and provide an efficient way to manage the growing collection of airline and manufacturer visual assets.

## runtime/

- `runtime/` is used for temporary files, minute log files and runtime state by the server and tracker.
- Files written here include:
  - `runtime/server.log` — Node server log (default)
  - `runtime/access.log` — HTTP access log (default)
  - `runtime/dashboard-state.json` — server state file
  - `runtime/piaware_aircraft_log_YYYYMMDD_HHMM.json` — per-minute NDJSON files produced/consumed by the tracker
- The directory is created at service start. The repo `.gitignore` excludes generated runtime files so they won't be committed.

If you prefer a different location, set the corresponding environment variables or edit `config.json`:

- `LOG_FILE`, `ACCESS_LOG_FILE`, and `STATE_FILE` environment variables control the file paths.


## Version History

### v4.0.0 (2026-12-13)
- **FAA SWIM FDPS live source**: real US traffic with callsigns, flight plans and ATC-assigned squawks; whole feed or a radius
- **CIFP route expansion**: filed NAS routes drawn as SID, en-route, lat/long and STAR waypoints with next fix and ETAs
- **Calculated flight phase** for FDPS (climb, cruise, descend, approach) from altitude, vertical rate and route
- **Tracker enrichment**: full airport names and aircraft type, model and registration in the Aircraft box
- **Live-only squawk page** in FDPS mode; SIMULATED DATA banner shown only for the simulator; Alt+P menu on every page

### v3.5.0 (2026-12-12)
- **Dedicated dashboard pages** for Live, Airlines, Flights, Positions, Squawk, Reception and Cache Status
- **Reception redesign** with presets/custom ranges, bearing and altitude charts, visible 3D altitude and coverage statistics
- **Cache Status redesign** with position, heatmap, database, API, logo, S3 and processing details
- **Automatic lateral separation**: en-route IFR conflicts receive a temporary `SEPxxxx` fly-to fix 12 nm away at a 45-degree offset, while the original route remains intact
- **Tracker fixes**: preserved zoom, registration/callsign resolution, explicit unavailable/not-live states and on-map separation vectors
- Refreshed the HTML guide and screenshots
- See [CHANGELOG.md](CHANGELOG.md) for the full list

### v3.0.0 (2026-12-12)
- **International routes**: Dublin, Heathrow, Munich, Paris CDG, Dubai, Haneda and Singapore, flown on the day's **North Atlantic Tracks** (pulled from the FAA at every sim start) and on **US airways** with SIDs and STARs at the North American end
- **Divert** (`/divert`, `/api/sim/divert/:hex`): send an airborne flight to another airport by its filed route or direct, onto a chosen STAR entry and ILS runway, with runways into the wind highlighted
- **ATC controls**: landing spacing, approach speeds, STAR open/close and moving a runway's arrivals; published STARs picked by arrival direction
- **Dashboard redesigned** in the heatmap v2 style; a **Pages** menu on the dashboard and heatmap v2; every hex code and callsign links to the tracker
- Inserted flights get an airline that serves their airports
- See [CHANGELOG.md](CHANGELOG.md) for the full list

### v2.6.0 (2026-12-11)
- **Simulator ATC**: go-around phase, landing separation incidents, departures that wait 60 s after a landing, and runway and approach commands (`/api/sim/runways`)
- **Insert flights** (`/insert-flights`, `POST /api/sim/flights`): arrivals in the air or departures on the ground, with live airport load, a Runways card and an airport diagram
- **Canada**: ten major Canadian airports with generated (not published) SIDs and STARs
- **`--speed N`**: run the simulator N times faster with unchanged ATC rules
- **Tracker, arrivals board and heatmap v2**: holding, next fix and runway details; incident log at `/api/incidents`
- **Docs**: [docs/SIM_ATC.md](docs/SIM_ATC.md) and [docs/SIM_VS_NAS.md](docs/SIM_VS_NAS.md)

### v2.5.0 (2026-12-11)
- **API v2** with the streaming heatmap and aircraft tracker, S3 worker threads, and server load fixes

### v2.4.1 (2026-12-10)
- **Arrival board stability**: `/api/flightplans` now serves from Node's in-memory cache instead of proxying to the simulator's bulk endpoint, eliminating "Fetch failed" errors caused by the simulator's single-threaded server blocking on large responses
- **Flightplan cache TTL**: raised from 5 s to 60 s so arrivals stay on the board for the full approach without disappearing between polls
- **Simulator state-restore crash**: fixed `AttributeError: 'IFRFlight' object has no attribute '_fp_cache'` on any flightplan request after the simulator restores saved state

### v2.0.1 (2025-12-06)
- **Enhanced Tile Proxy Server**: Improved aviation chart caching and performance
- **Repository Cleanup**: Removed cache files from version control, updated .gitignore
- **Production Ready**: Enhanced cache management and deployment hygiene

### v1.0.2 (2025-11-28)
- **Cross-Platform**: Fully compatible with Windows, Linux, and macOS
- **Auto-Bucket Creation**: S3 buckets automatically created on startup
- **Production Ready**: Systemd service for Linux, startup scripts for all platforms
- **Complete Documentation**: Setup guides for all platforms and installation methods
- **Docker Support**: Full Docker/docker-compose examples included

### v1.0.1 (2025-11-28)
- Added aircraft type display in Flights and Airlines tabs
- Enhanced airline statistics with "Now" indicator for active flights
- Added time range controls for position graph
- Improved sorting and filtering
- Fixed type field persistence to S3

### v1.0.0 (2025-11-27)
### v1.0.3 (2025-11-28)
- **Type Database & Metadata**: Added aircraft types database with Typecode → Manufacturer/Model/BodyType mapping. Types DB (123 entries) built and uploaded to S3.
- **UI Enhancements**: Live, Flights, Positions and Squawk tabs now show Manufacturer and Body Type; Flights saved to S3 include Manufacturer, Body Type, and Model.
- **API Enhancements**: `/api/cache-status` reports `typeDatabase` summary; `/api/flights`, `/api/squawk-transitions`, and `/api/position-timeseries-live` contain `manufacturer`/`bodyType` data where applicable.

- Initial release
- Live tracking, position caching, S3 storage
- Multiple visualizations and analytics tabs

## License

MIT License

## Author

Christopher Hull

## Documentation

- [CHANGELOG.md](CHANGELOG.md) - Version history and release notes
- [CONFIGURATION.md](CONFIGURATION.md) - Detailed configuration guide
- [SEAWEEDFS_SETUP.md](SEAWEEDFS_SETUP.md) - SeaweedFS installation and aircraft log retention
- [MINIO_SETUP.md](MINIO_SETUP.md) - MinIO setup and distribution notes
- [LINUX_SETUP.md](LINUX_SETUP.md) - Linux/Mac installation and systemd setup
- [AIRCRAFT_TRACKER.md](AIRCRAFT_TRACKER.md) - Python tracker script documentation
- [CROSSPLATFORM_SUMMARY.md](CROSSPLATFORM_SUMMARY.md) - Cross-platform implementation details
- [FUNCTIONS_DOCUMENTATION.md](FUNCTIONS_DOCUMENTATION.md) - API and function reference
- [Project Wiki](./wiki/Home.md) - Detailed multi-page documentation and guides

## Troubleshooting

### Common Issues

1. **"Cannot connect to PiAware"**
   - Verify PiAware is running and accessible
   - Check PIAWARE_URL in config.json matches your setup
   - Test: `curl http://piaware.local:8080/data/aircraft.json`

2. **"S3/MinIO connection failed"**
   - Ensure MinIO is running: `docker ps` or check MinIO service
   - Verify S3_ENDPOINT in config.json
   - Check credentials are correct

3. **"No data in dashboard"**
   - Wait 1-2 minutes for initial data collection
   - Check server logs for errors
   - Verify PiAware is receiving aircraft

4. **"Position cache empty"**
   - Cache fills from S3 on startup (may take several minutes)
   - Check S3 buckets contain data files
   - Review cache status in Cache tab

## Performance Notes

- **Memory Usage**: ~200-500MB depending on aircraft density and cache size
- **CPU Usage**: Minimal (~1-5%) during normal operation, spikes during background jobs
- **Storage**: ~100MB per day of position data, ~50MB per day of flight data
- **Network**: ~1-10 KB/s from PiAware (varies with traffic)

## Contributing

Issues and pull requests are welcome on GitHub.

## Support

For issues or questions, please open an issue on the GitHub repository.
