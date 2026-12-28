# AI Helper Guide (GitHub Copilot – GPT-5)

This project uses GitHub Copilot (GPT-5) as a coding assistant inside VS Code. Use this guide to collaborate efficiently with the AI on development, testing, and maintenance tasks.

## Principles
- Be specific: state the goal, constraints, file paths, and acceptance criteria.
- Prefer incremental changes: small PR-sized edits are easier to review.
- Ask for plans when tasks are multi-step; otherwise, keep requests short and direct.
- Let the AI run tests where possible; it will report results and next steps.
- The AI follows repository style, avoids unrelated refactors, and updates docs when changing behavior.

## Common Requests
- "Fix bug X in `lib/api-routes.js` and add a regression test."
- "Create a script to validate S3 data freshness and gaps over 1h."
- "Refactor `tools/test_s3_structure.py` to add a `--gaps-only` mode."
- "Bump version to 2.0.0, update CHANGELOG, and tag/push."

## Tools & Conventions
- Editor: VS Code, Windows environment, default shell `pwsh.exe`.
- File edits: AI uses patch-based edits and keeps changes minimal.
- Testing philosophy: target the changed area first, then broaden.
- Git hygiene: atomic commits with descriptive messages; tags for releases.

## Useful Commands

Configuration:
```powershell
# Interactive config menu (no JS editing required)
python tools/config_helper.py

# List all settings
python tools/config_helper.py --list

# Get a specific setting
python tools/config_helper.py --get piaware_url

# Set a specific setting
python tools/config_helper.py --set piaware_url=http://192.168.1.100:8080
```

Server & tests:
```powershell
# Start server
npm start

# Run all JS tests
npm test

# Switch data source (piaware | adsblol | fdps)
npm run configure:data-source -- fdps --lat 41.6106 --lon -86.7225 --radius-nm 0

# Start full stack in FAA FDPS mode (no simulator)
python -X utf8 tools/start-all.py --no-sim --no-browser

# Standalone FAA FDPS relay & CIFP navdb builder
npm run fdps:relay
npm run navdb:build

# Standalone companion dashboards
npm run fdps:trends          # FDPS Live Surge & Anomaly Radar (http://localhost:8766)
python tools/fs_web.py       # MSFS 2020 FS Live Map (http://localhost:8765)

# Run Python test suite (integration & S3 diagnostics)
python tools/test_all.py

# S3 structure/dates/gaps checks (UTC output)
python tools/test_s3_structure.py --structure-only
python tools/test_s3_structure.py --dates-only
python tools/test_s3_structure.py --logos-only
python tools/test_s3_structure.py --gaps-only
python tools/test_s3_structure.py           # full run

# Export missing logos to CSV
python tools/test_s3_structure.py --logos-only --logos-csv missing_logos.csv
```

Restart server (local or API):
```powershell
# Local restart and wait for health
python tools/restart_server.py --wait

# API-based restart (set token env var on server)
$env:RESTART_API_TOKEN = "<your-token>"
python tools/restart_server.py --use-api --wait
```

End-to-end update + restart:
```powershell
# Full flow: pull, install, tests, S3 check, restart
python tools/update-and-restart.py

# Fast path: pull, install, restart only
python tools/update-and-restart.py --fast

# Use API-based restart if token set
$env:RESTART_API_TOKEN = "<token>"
python tools/update-and-restart.py --use-api
```

Release helpers:
```powershell
# Bump version in package.json (edit), then
git add -A
git commit -m "chore(release): v2.0.0"
git tag v2.0.0
git push
git push --tags
```

## When Asking for Changes
Include:
- What to change and why.
- Where it lives (paths, APIs, functions).
- How to verify (tests, endpoint to curl, expected output).
- Any timeouts/backoffs (e.g., wait 3 minutes for squawk tests).

Example:
> Update `/api/piaware-status` to read from `/data/aircraft.json`, return the aircraft count and receiver lat/lon, and add a 3-minute server-uptime check so squawk tests skip early. Verify with `npm test` and by opening `/api/piaware-status` in a browser.

## Safety & Limits
- The AI avoids harmful or abusive content and won’t produce it on request.
- Copyright-respecting: it won’t paste third-party code beyond allowed snippets.
- If blocked by environment/permissions, it will propose safe alternatives.

## Contact Points
- Main docs: `README.md`, `CONFIGURATION.md`, `LINUX_SETUP.md`, `MINIO_SETUP.md`, `API_DOCUMENTATION.md`, `CHANGELOG.md`
- AI manifests: `project.json`, `api-hints.json`
- Companion docs & Pages guide: `docs/FDPS_TRENDS.md`, `docs/FS_LIVE_MAP.md`, `docs/SIM_ATC.md`, `docs/SIM_VS_NAS.md`, `docs/guide/index.html` (+ `docs/guide/img/`)
- Tests: `__tests__/`, `tools/test_all.py`, `tools/test_s3_structure.py`
- Server & tools: `server.js`, `lib/api-routes.js`, `lib/api-v2.js`, `config.json`, `tools/fdps-relay.js`, `tools/fdps_trends.py`, `tools/fdps_trends/index.html`, `tools/fs_web.py`
- S3: Buckets `aircraft-data` (read) and `aircraft-data-new` (write)

## Logo Paths
- S3 storage: `aircraft-data/logos/` (e.g., `logos/AAL.png`, `logos/CESSNA.png`)
  - Bucket and prefix configurable via `config.json` (see `s3.buckets.read` and logo prefix settings)
- Optional: `aircraft-data/manufacturer-logos/` (currently unused in this setup)
- API endpoints: `GET /api/v1logos/:code` and `GET /api/v2logos/:code`
  - Examples: `/api/v1logos/AAL` → `logos/AAL.png`, `/api/v1logos/CESSNA` → `logos/CESSNA.png`

## API Endpoints (Quick Reference)
Below are commonly-used server API endpoints you may ask the AI to change or use in tests. Include the HTTP method, required query parameters, and a short description when asking the AI to modify or consume them.

- `GET /api` and `GET /api/openapi.json`: self-documenting route index generated from inline `lib/route-docs.js` descriptions (enforced by `__tests__/route-docs.test.js`).
- `GET /api/data-source`: `{ provider, simulated }` (hides the SIMULATED DATA banner on live sources such as `fdps` and `adsblol`).
- FAA FDPS endpoints on `:3002`: `GET /api/fdps/status`, `GET /api/fdps/flights/:identifier`, `GET /api/fdps/flightplans`, `GET /api/fdps/positions`, `GET /api/fdps/track/:identifier`, `GET /api/fdps/messages`.
- Standalone companion services:
  - `GET http://localhost:8766/api/trends` (`tools/fdps_trends.py`, `npm run fdps:trends`): enriched anomaly `events`, separate `altitudeEvents` (≥ 4,000 ft), `airportSurges`, `centreSurges`, `totals`, `stats.mostCommonFix`, `stats.topFixes`, `stats.cancellationsByAirline`, `stats.topDepartures`, `stats.topArrivals`, `stats.topOperators`, `stats.topCentres`, and `timeline`.
  - `GET http://localhost:8765/api/state` (`tools/fs_web.py`): live MSFS 2020 SimConnect traffic, GPS progress, autopilot, and METAR/procedure endpoints.
- `GET /api/heatmap-data?hours=<n>`: returns 1nm grid heatmap cells for the past `<n>` hours. Response: `{ grid: [ { lat_min, lat_max, lon_min, lon_max, count }, ... ] }`.
- `GET /api/positions?hours=<n>`: returns recent positions. Optional `hours` limits lookback. `?live=1&recentSec=120&trail=3` returns only aircraft seen recently, each with its last few points (used by the v1 heatmap's live markers).
- API v2 (`lib/api-v2.js`, version 2.0.0, `X-API-Version` header): `GET /api/v2`, `GET /api/v2/live`, `GET /api/v2/heatmap?hours=<n>` (flat `cells` array), `GET /api/v2/track/:hex?minutes=<n>` (flat `points` array), plus the socket.io namespace `/v2`. That namespace sends `snapshot` on connect and per-field `delta` frames each tick, and the client can send `resync`. See `wiki/API.md`. Used by `/heatmap-v2`.
- `GET /api/position-timeseries-live?minutes=<n>&resolution=<m>`: returns time-bucketed position counts and aircraft lists for the recent minutes window.
- `GET /api/track?hex=<hex>&minutes=<n>`: returns recent track points for an aircraft hex; useful for drawing tails. Response: `{ track: [ { lat, lon, alt, timestamp }, ... ] }`.
- `GET /api/flights?...`: flights listing and filters (see `/api/flights` in server code). Individual `flight` endpoints exist for per-aircraft details.
- `POST /api/flights/batch` and `POST /api/aircraft/batch`: lightweight batch endpoints that accept JSON payloads (e.g. `{ icao24: ["abc123", ...] }`) and return enriched results to avoid many per-marker calls.
- `GET /api/squawk-transitions`: returns squawk transition aggregates and enriched fields where available.
- `GET /api/aircraft/:icao24`: returns aircraft DB info for given `icao24` (registration, model, manufacturer when present).
- `GET /api/v1logos/:airlineCode` and `GET /api/v2logos/:airlineCode`: logo image endpoints.
- `GET /api/health` and `GET /api/server-status`: health and runtime status endpoints used in headless captures.
- `GET /api/cache-status` and `GET /api/heatmap-cache-clear`: cache inspection and clear endpoints.
- `POST /api/restart`: CI/ops restart endpoint (requires `RESTART_API_TOKEN` configured).

When requesting AI edits that touch API behavior, include the endpoint, expected request shape, expected response (example), and any performance constraints (e.g. avoid scanning all S3 files for high-frequency UI calls).

## Workspace Rules & Conventions
- Keep `project.json` and `api-hints.json` aligned whenever services, ports, data sources, or endpoints change.
- `.gitignore` ignores `*.py` and `*.json` by default — add an explicit `!path` allowlist entry for any new tracked Python or JSON file.
- Keep `README.md`, `CHANGELOG.md`, `API_DOCUMENTATION.md`, `tools/README.md`, `docs/*.md`, `wiki/*.md`, and the GitHub Pages `.io` guide (`docs/guide/index.html` + `docs/guide/img/`) in sync when shipping features or new services.
- Never commit `.env`, credentials, `runtime/`, CIFP zips, `runtime/nas-navdb.json`, `tools/*.ndjson`, `tools/sim_state.json*`, or test screenshots.
- Do not run `npm run fdps:harness` while `tools/fdps-relay.js` is running — both share one Solace queue.
- Use the workspace `logger` skill to append an entry (`date` `YYYY-MM-DD`, `time` `HH:MM:SS`, `action`, `detail`) to `logger.json` after meaningful work, releases, or `project.json` updates.
