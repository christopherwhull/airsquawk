const { GetObjectCommand } = require('@aws-sdk/client-s3');
const { listS3Files, downloadAndParseS3File } = require('./s3-helpers');
const { execSync } = require('child_process');
const fs = require('fs');
const path = require('path');
const { installRouteDocs, serveRouteDocs } = require('./route-docs');
const { findFlightPlans, filterFlightPlans, normalizeIdentifier } = require('./fdps-flightplans');
const { parsePositionQuery, currentPositions, pointToObject } = require('./fdps-positions');
const { fdpsHex, toSimFlightPlan, findByHex: findFdpsByHex, findByIdentifier: findFdpsByIdentifier } = require('./fdps-live');
const { defaultNavDb } = require('./nas-navdb');

// Lazy-initialized fetch (node-fetch is ESM-only; import once and reuse)
let _nodeFetch = null;
async function simFetch(url, opts) {
    if (!_nodeFetch) _nodeFetch = (await import('node-fetch')).default;
    return _nodeFetch(url, opts);
}

// Aircraft list cache
let _acCache = null;
let _acCacheExpiresAt = 0;
const AC_CACHE_TTL_MS = 2000;
async function cachedAircraftList() {
    const now = Date.now();
    if (_acCache && _acCacheExpiresAt > now) return _acCache;
    const upstream = await simFetch('http://localhost:8080/data/aircraft.json', { timeout: 10000 });
    if (!upstream.ok) throw new Error(`Sim returned ${upstream.status}`);
    _acCache = await upstream.json();
    _acCacheExpiresAt = now + AC_CACHE_TTL_MS;
    return _acCache;
}

// All flight plans in one upstream request (sim's /data/flightplans.json)
let _fpAll = null;
let _fpAllExpiresAt = 0;
let _fpAllInflight = null;
const FP_ALL_TTL_MS = 5000;
async function cachedAllFlightplans() {
    const now = Date.now();
    if (_fpAll && _fpAllExpiresAt > now) return _fpAll;
    if (_fpAllInflight) return _fpAllInflight;
    _fpAllInflight = (async () => {
        try {
            const upstream = await simFetch('http://localhost:8080/data/flightplans.json', { timeout: 10000 });
            if (!upstream.ok) throw new Error(`Sim returned ${upstream.status}`);
            const body = await upstream.json();
            const list = Array.isArray(body) ? body : (body.flightplans || []);
            _fpAll = list;
            _fpAllExpiresAt = Date.now() + FP_ALL_TTL_MS;
            // Keep the per-hex cache warm too
            const exp = Date.now() + FP_CACHE_TTL_MS;
            for (const fp of list) if (fp && fp.hex) _fpCache.set(fp.hex, { data: fp, expiresAt: exp });
            return list;
        } finally {
            _fpAllInflight = null;
        }
    })();
    return _fpAllInflight;
}

// Flightplan response cache: hex -> { data, expiresAt }
const _fpCache = new Map();
// Short TTL: phase and runway assignment change minute to minute (approach,
// go-around), and the pages that show them refresh every 5 s.
const FP_CACHE_TTL_MS = 5000;
async function cachedFlightplan(hex) {
    const now = Date.now();
    const entry = _fpCache.get(hex);
    if (entry && entry.expiresAt > now) return entry.data;
    const upstream = await simFetch(`http://localhost:8080/data/flightplan/${encodeURIComponent(hex)}`, { timeout: 10000 });
    if (upstream.status === 410) {
        // Landed: hand back the landing record (not cached; callers check .landed)
        const gone = await upstream.json().catch(() => ({ status: 'landed', hex }));
        return { landed: true, body: gone };
    }
    if (!upstream.ok) return null;
    const data = await upstream.json();
    _fpCache.set(hex, { data, expiresAt: now + FP_CACHE_TTL_MS });
    return data;
}

// Function to check if server files have been modified since server start
function checkServerFilesModified() {
    const serverFiles = [
        'server.js',
        'lib/api-routes.js',
        'lib/s3-helpers.js',
        'lib/logger.js',
        'lib/databases.js'
    ];

    for (const file of serverFiles) {
        try {
            const filePath = path.join(__dirname, '..', file);
            const stats = fs.statSync(filePath);
            if (stats.mtime.getTime() > serverStartTs) {
                return true; // File was modified after server started
            }
        } catch (err) {
            // File doesn't exist or can't be read, continue checking others
            continue;
        }
    }
    return false; // No files modified after server start
}

// Server startup metadata (calculated at module load)
let serverStartTs = Date.now();
let serverStartIso = new Date(serverStartTs).toISOString();
let serverGitCommit = '';
let serverGitDirty = false;
// Allow tests and environments to override git status via env vars
if (process.env.GIT_COMMIT_OVERRIDE) {
    serverGitCommit = process.env.GIT_COMMIT_OVERRIDE;
    serverGitDirty = (process.env.GIT_DIRTY_OVERRIDE && process.env.GIT_DIRTY_OVERRIDE.toLowerCase() === 'true') || false;
} else if (process.env.NODE_ENV === 'test') {
    // In tests, default to non-dirty test commit to avoid flakiness
    serverGitCommit = 'test';
    serverGitDirty = false;
} else {
    try {
        serverGitCommit = execSync('git rev-parse --short HEAD', { encoding: 'utf8' }).trim();
        const status = execSync('git status --porcelain', { encoding: 'utf8' }).trim();
        serverGitDirty = status.length > 0;
    } catch (err) {
        // If git is not available or error occurs, leave empty and continue
        serverGitCommit = '';
        serverGitDirty = false;
    }
}
const { getAirlineDatabase } = require('./databases');
const { computeAirlineStatsData, computeSquawkTransitionsData, computeSquawkTransitionsDataByTimeRange, computeHistoricalStatsData } = require('./aggregators');
const aircraftDB = require('./aircraft-database');
const aircraftTypesDB = require('./aircraft-types-db');

let aircraftCache = null;
let heatmapCache = new Map();
let allHeatmapPositions = null;
let heatmapPositionsLastLoaded = null;
let heatmapLoadInProgress = false;

// Helper to clear cache
function clearHeatmapCache() {
    heatmapCache.clear();
    allHeatmapPositions = null; // Also clear positions cache
    heatmapPositionsLastLoaded = null;
    console.log('[heatmap] Cache cleared');
}

async function loadAircraftCache() {
    if (aircraftCache) return aircraftCache;
    try {
        const fs = require('fs').promises;
        const data = await fs.readFile('opensky_aircraft_cache.json', 'utf8');
        aircraftCache = JSON.parse(data);
        const aircraftCount = Object.keys(aircraftCache.aircraft || {}).length;
        console.log('✓ Loaded aircraft cache with', aircraftCount, 'entries');
        return aircraftCache;
    } catch (error) {
        console.error('✗ Error loading aircraft cache:', error.message);
        return {};
    }
}

async function loadAllHeatmapPositions(s3, readBucket) {
    if (allHeatmapPositions) return allHeatmapPositions;
    
    console.log('Loading heatmap positions into memory (last 7 days first)...');
    const startTime = Date.now();
    
    // Load aircraft cache first
    await loadAircraftCache();
    
    // Get all files from both minute and hourly directories
    console.log('--- Loading heatmap data from all available sources (minute + hourly) ---');
    const minuteFiles = await listS3Files(s3, readBucket, 'data/piaware_aircraft_log');
    const hourlyFiles = await listS3Files(s3, readBucket, 'data/hourly/positions_');
    const files = [...minuteFiles, ...hourlyFiles];
    console.log(`Found ${minuteFiles.length} minute files and ${hourlyFiles.length} hourly files. Total: ${files.length} files.`);
    
    allHeatmapPositions = [];
    let totalRecords = 0;
    let globalEnrichedCount = 0;
    
    // Determine cutoff for last 7 days
    const sevenDaysAgo = Date.now() - (7 * 24 * 60 * 60 * 1000);
    
    // Sort files by name (most recent first for better UX - load recent data first)
    const sortedFiles = [...files].sort((a, b) => b.Key.localeCompare(a.Key));
    
    console.log(`[heatmap] Loading last 7 days first, then remaining historical data...`);
    
    for (const file of sortedFiles) {
        try {
            const records = await downloadAndParseS3File(s3, readBucket, file.Key);
            totalRecords += records.length;
            
            let enrichedCount = 0;
            for (const record of records) {
                // Normalize keys - S3 files use lowercase, piaware uses uppercase
                const icao = record.ICAO || record.hex || record.icao;
                const aircraftType = record.Aircraft_type || record.aircraft_type;
                
                // Enrich with aircraft database data
                const aircraft = aircraftCache.aircraft ? aircraftCache.aircraft[icao] : null;
                if (aircraft && aircraft.typecode) {
                    record.Aircraft_type = aircraft.typecode;
                    enrichedCount++;
                    globalEnrichedCount++;
                }
                
                // Enrich with type info (manufacturer, body type) - same as flights page
                if (record.Aircraft_type && record.Aircraft_type !== 'N/A') {
                    const typeInfo = aircraftTypesDB.lookup(record.Aircraft_type);
                    if (typeInfo) {
                        record.manufacturer = typeInfo.manufacturer;
                        record.bodyType = typeInfo.bodyType;
                    }
                }
                
                // Get position data
                const lat = record.Latitude || record.lat;
                const lon = record.Longitude || record.lon;
                const timestamp = record.Timestamp || record.First_Seen || record.Last_Seen || record.firstSeen || record.lastSeen;
                const flight = record.Flight || record.Ident || record.flight;
                const registration = record.Registration || record.registration;
                
                if (lat && lon && typeof lat === 'number' && typeof lon === 'number') {
                    allHeatmapPositions.push({
                        lat,
                        lon,
                        timestamp,
                        hex: icao,
                        Aircraft_type: record.Aircraft_type,
                        aircraft_type: record.Aircraft_type,
                        Flight: flight,
                        manufacturer: record.manufacturer,
                        bodyType: record.bodyType,
                        ICAO: icao,
                        Registration: registration
                    });
                }
            }
            if (enrichedCount > 0) {
                console.log(`[heatmap] File ${file.Key}: enriched ${enrichedCount}/${records.length} records`);
            }
        } catch (error) {
            console.warn(`Error loading file ${file.Key}:`, error.message);
        }
    }
    
    const duration = Date.now() - startTime;
    
    // Count positions with enrichment
    let withType = 0, withManufacturer = 0, withTimestamp = 0;
    for (const pos of allHeatmapPositions) {
        if (pos.Aircraft_type && pos.Aircraft_type !== 'N/A') withType++;
        if (pos.manufacturer) withManufacturer++;
        if (pos.timestamp) withTimestamp++;
    }
    
    console.log(`✓ Loaded ${allHeatmapPositions.length} positions from ${totalRecords} records in ${duration}ms`);
    console.log(`  - Enriched during loading: ${globalEnrichedCount} records`);
    console.log(`  - With Aircraft_type: ${withType} (${(withType/allHeatmapPositions.length*100).toFixed(1)}%)`);
    console.log(`  - With Manufacturer: ${withManufacturer} (${(withManufacturer/allHeatmapPositions.length*100).toFixed(1)}%)`);
    console.log(`  - With Timestamp: ${withTimestamp} (${(withTimestamp/allHeatmapPositions.length*100).toFixed(1)}%)`);
    console.log(`[heatmap] Ready for 31-day historical queries (currently loaded up to 31 days)`);
    return allHeatmapPositions;
}

function setupApiRoutes(app, s3, readBucket, writeBucket, getInMemoryState, cache = {}, positionCache = null, opts = {}) {
    // Routes below may carry an inline description object (see lib/route-docs.js)
    installRouteDocs(app);
    serveRouteDocs(app, {
        title: 'AirSquawk API',
        version: require('../package.json').version,
        description: 'Dashboard server routes. Simulator routes proxy the PiAware simulator on :8080.',
    });

    app.get('/api/fdps/status', {
        summary: 'FAA FDPS Solace relay status',
        tags: ['fdps'],
        responses: { 200: 'Relay status', 503: 'Relay not running or status unavailable' },
    }, (req, res) => {
        const statusFile = path.join(__dirname, '..', 'runtime', 'fdps-status.json');
        if (!fs.existsSync(statusFile)) {
            return res.status(503).json({ status: 'unconfigured', provider: 'faa-fdps' });
        }
        try {
            const status = JSON.parse(fs.readFileSync(statusFile, 'utf8'));
            res.json(status);
        } catch (error) {
            res.status(503).json({ status: 'invalid_status', provider: 'faa-fdps', error: error.message });
        }
    });

    app.get('/api/fdps/messages', {
        summary: 'Recent raw FAA FDPS messages',
        tags: ['fdps'],
        responses: { 200: 'Recent NDJSON records', 503: 'Message log unavailable' },
    }, (req, res) => {
        const messageFile = path.join(__dirname, '..', 'runtime', 'fdps-messages.ndjson');
        if (!fs.existsSync(messageFile)) {
            return res.status(503).json({ status: 'no_messages', provider: 'faa-fdps' });
        }
        try {
            const limit = Math.min(Math.max(Number(req.query.limit) || 20, 1), 500);
            const lines = fs.readFileSync(messageFile, 'utf8').trim().split('\n').filter(Boolean);
            const records = lines.slice(-limit).reverse().map(line => JSON.parse(line));
            res.json({ provider: 'faa-fdps', count: records.length, messages: records });
        } catch (error) {
            res.status(503).json({ status: 'read_failed', provider: 'faa-fdps', error: error.message });
        }
    });

    // Snapshots written by tools/fdps-relay.js, parsed again only when the file changes.
    function cachedSnapshotReader(file) {
        let cache = { mtimeMs: null, size: null, snapshot: null };
        return () => {
            const stat = fs.statSync(file);
            if (stat.mtimeMs !== cache.mtimeMs || stat.size !== cache.size) {
                cache = { mtimeMs: stat.mtimeMs, size: stat.size, snapshot: JSON.parse(fs.readFileSync(file, 'utf8')) };
            }
            return cache.snapshot;
        };
    }
    const fdpsFlightPlanFile = path.join(__dirname, '..', 'runtime', 'fdps-flightplans.json');
    const fdpsTrackFile = path.join(__dirname, '..', 'runtime', 'fdps-tracks.json');
    const readFdpsFlightPlans = cachedSnapshotReader(fdpsFlightPlanFile);
    const readFdpsTracks = cachedSnapshotReader(fdpsTrackFile);

    // The configured live source: piaware (receiver or simulator), adsblol or fdps.
    function liveProvider() {
        return require('../config-loader').getAll().dataSource?.provider || 'piaware';
    }

    // Simulated data: the piaware provider reading a local feed (the simulator on localhost).
    // adsb.lol, FAA FDPS and a real receiver are live traffic.
    function isSimulatedSource(dataSource = {}) {
        return (dataSource.provider || 'piaware') === 'piaware'
            && /localhost|127\.0\.0\.1/.test(dataSource.piAwareUrl || '');
    }

    // FDPS flight plans in simulator shape, routes expanded with the FAA CIFP index when there is
    // one (opts.navDb: a loader with get(), see lib/nas-navdb.js; tests inject their own).
    function fdpsSimFlightPlan(record) {
        const loader = opts.navDb || defaultNavDb();
        // The tracked aircraft's vertical rate (from successive FDPS reports) for the calculated phase
        let tracked = null;
        try { tracked = ((getInMemoryState && getInMemoryState().aircraftTracking) || {})[fdpsHex(record)]; } catch { tracked = null; }
        const verticalRateFpm = tracked && Number.isFinite(tracked.baro_rate) ? tracked.baro_rate : null;
        return toSimFlightPlan(record, { navdb: loader.get(), verticalRateFpm });
    }

    const fdpsFlightPlanExample = {
        gufi: '2944bf55-fb8c-4024-9e51-7e9f35f02025', callsign: 'DAL8924', status: 'PROPOSED',
        departure: 'KSLC', arrival: 'KDEN', departureTime: { estimated: '2026-12-13T06:30:00Z' },
        route: 'KSLC.RUGGD3.PERTY..KAMPR.LONGZ4.KDEN/0058', flightRules: 'IFR', aircraftType: 'B752',
        aircraftAddress: 'A6893E', registration: 'N649DL', requestedAltitudeFt: 31000, requestedSpeedKt: 463,
        position: { lat: 40.79, lon: -111.97, altitudeFt: 12000, speedKt: 280, time: '2026-12-13T06:41:00Z' },
        messageTypes: ['FH', 'TH'], updatedAt: '2026-12-13T06:41:02.000Z',
    };

    app.get('/api/fdps/flights/:identifier', {
        summary: 'FAA FDPS flight plans for a callsign, ICAO hex, registration, GUFI or FDPS flight plan id (case and spaces ignored), newest first',
        tags: ['fdps'],
        params: { identifier: 'callsign (DAL8924), ICAO hex (a6893e), registration (N649DL), GUFI or flight plan id' },
        query: { limit: 'most flight plans to return, 1-100 (default 10)' },
        example: { provider: 'faa-fdps', identifier: 'DAL8924', generatedAt: '2026-12-13T06:41:05.000Z', count: 1, flights: [fdpsFlightPlanExample] },
        responses: { 503: 'No flight plan snapshot yet (relay not running or no flight messages received)' },
    }, (req, res) => {
        if (!fs.existsSync(fdpsFlightPlanFile)) {
            return res.status(503).json({ status: 'no_flight_plans', provider: 'faa-fdps' });
        }
        try {
            const identifier = normalizeIdentifier(req.params.identifier);
            if (!identifier) return res.status(400).json({ error: 'identifier is required' });
            const limit = Math.min(Math.max(Number(req.query.limit) || 10, 1), 100);
            const snapshot = readFdpsFlightPlans();
            const flights = findFlightPlans(snapshot.flights || [], identifier).slice(0, limit);
            res.json({ provider: 'faa-fdps', identifier, generatedAt: snapshot.generatedAt, count: flights.length, flights });
        } catch (error) {
            res.status(503).json({ status: 'lookup_failed', provider: 'faa-fdps', error: error.message });
        }
    });

    app.get('/api/fdps/flightplans', {
        summary: 'Current FAA FDPS flight plans, newest first, with optional filters',
        tags: ['fdps'],
        query: {
            dep: 'departure airport, e.g. KORD',
            arr: 'arrival airport, e.g. KDEN',
            status: 'FDPS flight status: PROPOSED, ACTIVE, CANCELLED, COMPLETED or DROPPED',
            callsign: 'callsign prefix, e.g. UAL',
            route: '1 to list only flights whose plan has a route',
            limit: 'most flight plans to return, 1-1000 (default 100)',
        },
        example: { provider: 'faa-fdps', generatedAt: '2026-12-13T06:41:05.000Z', total: 5321, matched: 1, count: 1, flights: [fdpsFlightPlanExample] },
        responses: { 503: 'No flight plan snapshot yet (relay not running or no flight messages received)' },
    }, (req, res) => {
        if (!fs.existsSync(fdpsFlightPlanFile)) {
            return res.status(503).json({ status: 'no_flight_plans', provider: 'faa-fdps' });
        }
        try {
            const limit = Math.min(Math.max(Number(req.query.limit) || 100, 1), 1000);
            const snapshot = readFdpsFlightPlans();
            const all = snapshot.flights || [];
            const matched = filterFlightPlans(all, {
                dep: req.query.dep,
                arr: req.query.arr,
                status: req.query.status,
                callsign: req.query.callsign,
                withRoute: req.query.route === '1' || req.query.route === 'true',
            });
            res.json({
                provider: 'faa-fdps',
                generatedAt: snapshot.generatedAt,
                total: all.length,
                matched: matched.length,
                count: Math.min(matched.length, limit),
                flights: matched.slice(0, limit),
            });
        } catch (error) {
            res.status(503).json({ status: 'read_failed', provider: 'faa-fdps', error: error.message });
        }
    });

    app.get('/api/fdps/positions', {
        summary: 'Current FAA FDPS position reports (radar tracks), freshest first, filterable by area and age. Separate from the live ADS-B/simulator aircraft.',
        tags: ['fdps'],
        query: {
            bbox: 'minLat,minLon,maxLat,maxLon',
            lat: 'centre latitude for a radius filter (with lon)',
            lon: 'centre longitude for a radius filter (with lat)',
            radiusNm: 'radius around lat/lon in nautical miles (default 250)',
            maxAge: 'oldest report to include, in seconds (default 120; 0 for any age)',
            limit: 'most positions to return, 1-20000 (default 5000)',
        },
        example: {
            provider: 'faa-fdps', generatedAt: '2026-12-13T06:41:05.000Z', total: 3, count: 1,
            positions: [{ gufi: 'fdda70a4-d565-4f4d-870e-2071a060c42e', callsign: 'AAL1729', hex: 'a540e3', lat: 33.515278, lon: -117.274444,
                altitudeFt: 24700, speedKt: 462, trackDeg: 112, time: '2026-12-13T05:59:53Z', ageSeconds: 12,
                departure: 'KLAX', arrival: 'KMIA', aircraftType: 'A21N', status: 'ACTIVE', centre: 'ZLA' }],
        },
        responses: { 400: 'Invalid bbox, radius or maxAge', 503: 'No flight plan snapshot yet (relay not running or no flight messages received)' },
    }, (req, res) => {
        const parsedQuery = parsePositionQuery(req.query);
        if (parsedQuery.error) return res.status(400).json({ error: parsedQuery.error });
        if (!fs.existsSync(fdpsFlightPlanFile)) {
            return res.status(503).json({ status: 'no_flight_plans', provider: 'faa-fdps' });
        }
        try {
            const limit = Math.min(Math.max(Number(req.query.limit) || 5000, 1), 20000);
            const snapshot = readFdpsFlightPlans();
            const positions = currentPositions(snapshot.flights || [], parsedQuery.filters);
            res.json({
                provider: 'faa-fdps',
                generatedAt: snapshot.generatedAt,
                total: positions.length,
                count: Math.min(positions.length, limit),
                positions: positions.slice(0, limit),
            });
        } catch (error) {
            res.status(503).json({ status: 'read_failed', provider: 'faa-fdps', error: error.message });
        }
    });

    app.get('/api/fdps/track/:identifier', {
        summary: 'Recent FAA FDPS position reports for a flight (callsign, ICAO hex, registration, GUFI or flight plan id), oldest point first',
        tags: ['fdps'],
        params: { identifier: 'callsign (AAL1729), ICAO hex (a540e3), registration, GUFI or flight plan id' },
        query: { limit: 'most matching flights to return, 1-10 (default 1, the most recently updated)' },
        example: {
            provider: 'faa-fdps', identifier: 'AAL1729', generatedAt: '2026-12-13T06:41:00.000Z', windowMinutes: 60, spacingSeconds: 30, count: 1,
            flights: [{ gufi: 'fdda70a4-d565-4f4d-870e-2071a060c42e', callsign: 'AAL1729', departure: 'KLAX', arrival: 'KMIA', status: 'ACTIVE',
                points: [{ time: '2026-12-13T05:59:23Z', lat: 33.41, lon: -117.5, altitudeFt: 21800, speedKt: 455, trackDeg: 112 }] }],
        },
        responses: { 503: 'No flight plan or track snapshot yet (relay not running or no position reports received)' },
    }, (req, res) => {
        if (!fs.existsSync(fdpsFlightPlanFile) || !fs.existsSync(fdpsTrackFile)) {
            return res.status(503).json({ status: 'no_tracks', provider: 'faa-fdps' });
        }
        try {
            const identifier = normalizeIdentifier(req.params.identifier);
            if (!identifier) return res.status(400).json({ error: 'identifier is required' });
            const limit = Math.min(Math.max(Number(req.query.limit) || 1, 1), 10);
            const trackSnapshot = readFdpsTracks();
            const trackMap = trackSnapshot.tracks || {};
            const flights = findFlightPlans(readFdpsFlightPlans().flights || [], identifier)
                .filter(record => Array.isArray(trackMap[record.key]))
                .slice(0, limit)
                .map(record => ({
                    gufi: record.gufi,
                    callsign: record.callsign,
                    departure: record.departure,
                    arrival: record.arrival,
                    aircraftType: record.aircraftType,
                    status: record.status,
                    points: trackMap[record.key].map(pointToObject),
                }));
            res.json({
                provider: 'faa-fdps',
                identifier,
                generatedAt: trackSnapshot.generatedAt,
                windowMinutes: trackSnapshot.windowMinutes,
                spacingSeconds: trackSnapshot.spacingSeconds,
                count: flights.length,
                flights,
            });
        } catch (error) {
            res.status(503).json({ status: 'read_failed', provider: 'faa-fdps', error: error.message });
        }
    });

    // Text submitted to the AI adapter is untrusted. Keep validation here as
    // well as in the adapter so every caller gets the same response contract.
    app.post('/api/gemini/summarize', {
        summary: 'Summarize text without allowing it to override the summarization instruction',
        tags: ['ai'],
        body: { text: 'Text to summarize (1-20000 characters)' },
        responses: { 400: 'Invalid text', 500: 'Summarization failed' },
    }, async (req, res) => {
        const text = req.body && typeof req.body.text === 'string' ? req.body.text.trim() : '';
        if (!text) return res.status(400).json({ error: 'text is required' });
        if (text.length > 20000) return res.status(400).json({ error: 'text exceeds 20000 characters' });
        const maxSentences = Number.isInteger(req.body.maxSentences)
            ? Math.min(Math.max(req.body.maxSentences, 1), 10)
            : 3;
        const timeout = Number.isFinite(req.body.timeout)
            ? Math.min(Math.max(req.body.timeout, 1000), 120000)
            : undefined;
        try {
            const { summarize } = require('./gemini-agent');
            const summary = await summarize(text, {
                maxSentences,
                timeout
            });
            res.json({ summary });
        } catch (err) {
            res.status(500).json({ error: 'Failed to summarize text' });
        }
    });

    // --- Heatmap Data Endpoint ---
    app.get('/api/heatmap-data', async (req, res) => {
        try {
            const hours = parseInt(req.query.hours || '24', 10);
            const positions = positionCache?.getPositionsByTimeWindow(hours) || getInMemoryState()?.positions || [];
            
            const grid = {};
            // 1 NM = 1.852 km, 1 degree ≈ 111 km, so 1 NM ≈ 0.0167 degrees
            const gridSize = 1.852 / 111; // ~0.0167 degrees = 1 nautical mile
            cache.lastHeatmapProcessing = Date.now();
            
            for (const pos of positions) {
                if (!pos.lat || !pos.lon || typeof pos.lat !== 'number' || typeof pos.lon !== 'number') continue;
                
                const latIdx = Math.floor(pos.lat / gridSize);
                const lonIdx = Math.floor(pos.lon / gridSize);
                const key = `${latIdx},${lonIdx}`;
                
                if (!grid[key]) {
                    grid[key] = {
                        lat_min: latIdx * gridSize,
                        lat_max: (latIdx + 1) * gridSize,
                        lon_min: lonIdx * gridSize,
                        lon_max: (lonIdx + 1) * gridSize,
                        count: 0
                    };
                }
                grid[key].count++;
            }
            
            res.json({ grid: Object.values(grid) });
        } catch (error) {
            console.error('Error in heatmap endpoint:', error);
            res.status(500).json({ error: 'Failed to generate heatmap data' });
        }
    });

    // --- Position Timeseries Live Endpoint (from position cache) ---
    app.get('/api/position-timeseries-live', async (req, res) => {
        try {
            const resolution = parseInt(req.query.resolution || '1', 10);
            
            // Get state from in-memory tracking
            const state = getInMemoryState ? getInMemoryState() : {};
            const positionHistory = state.positionHistory || [];
            
            // Determine time window
            let cutoff, now;
            if (req.query.startTime && req.query.endTime) {
                // Use explicit time range
                cutoff = parseInt(req.query.startTime, 10);
                now = parseInt(req.query.endTime, 10);
            } else {
                // Fall back to minutes parameter
                const minutes = parseInt(req.query.minutes || '10', 10);
                now = Date.now();
                cutoff = now - (minutes * 60 * 1000);
            }
            
            // Filter positions by time window
            const windowPositions = positionHistory.filter(p => p.timestamp && p.timestamp >= cutoff && p.timestamp <= now);
            
            // Group by resolution buckets
            const buckets = {};
            for (const pos of windowPositions) {
                const bucketTime = Math.floor(pos.timestamp / (resolution * 60 * 1000)) * (resolution * 60 * 1000);
                if (!buckets[bucketTime]) {
                        buckets[bucketTime] = {
                            timestamp: bucketTime,
                            positionCount: 0,
                            aircraftCount: new Set(),
                            flightCount: new Set(),
                            airlineCount: new Set(),
                            manufacturerCounts: {}
                        };
                }
                
                buckets[bucketTime].positionCount++;
                if (pos.hex) buckets[bucketTime].aircraftCount.add(pos.hex);
                if (pos.flight && pos.flight.trim()) buckets[bucketTime].flightCount.add(pos.flight);
                if (pos.airline && pos.airline.trim()) buckets[bucketTime].airlineCount.add(pos.airline);
            }
            
            // Convert to array and compute final counts
            // Convert manufacturerCounts sets to object counts
            for (const bucket of Object.values(buckets)) {
                // For each aircraft in the bucket, attempt to resolve manufacturer
                for (const hex of bucket.aircraftCount) {
                    try {
                        const ac = aircraftDB.lookup(hex);
                        const tcode = ac?.typecode || '';
                        const ti = aircraftTypesDB.lookup(tcode);
                        const manu = ti?.manufacturer || null;
                        if (manu) bucket.manufacturerCounts[manu] = (bucket.manufacturerCounts[manu] || 0) + 1;
                    } catch (err) {
                        // ignore lookup errors
                    }
                }
            }

            const timeseries = Object.values(buckets)
                .map(bucket => ({
                    timestamp: bucket.timestamp,
                    positionCount: bucket.positionCount,
                    aircraft: Array.from(bucket.aircraftCount),
                    flights: Array.from(bucket.flightCount),
                    airlines: Array.from(bucket.airlineCount)
                    , manufacturers: bucket.manufacturerCounts || {}
                }))
                .sort((a, b) => a.timestamp - b.timestamp);
            
            res.json(timeseries);
        } catch (error) {
            console.error('Error in position-timeseries-live endpoint:', error);
            res.status(500).json({ error: 'Failed to generate position timeseries' });
        }
    });

    // --- Reception Range Endpoint ---
    app.get('/api/reception-range', async (req, res) => {
        try {
            const hasStart = req.query.startTime !== undefined;
            const hasEnd = req.query.endTime !== undefined;
            if (hasStart !== hasEnd) {
                return res.status(400).json({ error: 'startTime and endTime must be provided together' });
            }

            let endTime = Date.now();
            let startTime = endTime - (24 * 60 * 60 * 1000);
            if (hasStart && hasEnd) {
                startTime = Number(req.query.startTime);
                endTime = Number(req.query.endTime);
                if (!Number.isFinite(startTime) || !Number.isFinite(endTime) || startTime >= endTime) {
                    return res.status(400).json({ error: 'startTime and endTime must be valid milliseconds with startTime before endTime' });
                }
            } else {
                const hours = Number.parseInt(req.query.hours || '24', 10);
                if (!Number.isFinite(hours) || hours <= 0) {
                    return res.status(400).json({ error: 'hours must be a positive integer' });
                }
                startTime = endTime - (hours * 60 * 60 * 1000);
            }
            const hours = Math.max((endTime - startTime) / (60 * 60 * 1000), 1 / 60);
            
            // Get receiver coordinates if available
            const state = getInMemoryState ? getInMemoryState() : {};
            const receiverLat = state.receiver_lat;
            const receiverLon = state.receiver_lon;
            
            // Prefer real position tracks from the position cache: they carry
            // lat/lon/alt for every report, which is what reception coverage
            // needs. Flight records only contribute start/end points (2 per
            // flight), which produces a sparse, misleading coverage picture -
            // only use them as a fallback when the cache is empty (cold start).
            const cacheHours = Math.max((Date.now() - startTime) / (60 * 60 * 1000), 1 / 60);
            let positions = (positionCache?.getPositionsByTimeWindow(cacheHours) || [])
                .filter(position => !Number.isFinite(position.timestamp)
                    || (position.timestamp >= startTime && position.timestamp <= endTime));
            console.log('[reception] Positions from cache:', positions.length);
            
            if (positions.length === 0) {
            console.log('[reception] Position cache empty, loading positions from flights data...');
            
            // Load flight files from S3
            try {
                const s3Files = await listS3Files(s3, writeBucket, 'flights/', 1000, 1);
                cache.s3Reads = (cache.s3Reads || 0) + 1;
                cache.lastRead = Date.now();
                const flightFiles = (s3Files || []).filter(f => 
                    f.Key && (f.Key.startsWith('flights/hourly/') || f.Key.startsWith('flights/daily/'))
                );
                
                const { GetObjectCommand } = require('@aws-sdk/client-s3');
                
                for (const file of flightFiles) {
                    try {
                        const command = new GetObjectCommand({ Bucket: writeBucket, Key: file.Key });
                        const response = await s3.send(command);
                        const chunks = [];
                        for await (const chunk of response.Body) {
                            chunks.push(chunk);
                        }
                        const body = Buffer.concat(chunks).toString('utf-8');
                        const flights = JSON.parse(body);
                        
                        for (const flight of flights) {
                            if (!flight.start_lat || !flight.start_lon || !flight.start_time) continue;
                            const flightStartTime = new Date(flight.start_time).getTime();
                            if (flightStartTime < startTime || flightStartTime > endTime) continue;
                            
                            // Use flight start position with max altitude
                            positions.push({
                                lat: flight.start_lat,
                                lon: flight.start_lon,
                                alt_baro: flight.max_alt_ft || 0,
                                hex: flight.hex || flight.icao || null,
                                timestamp: flightStartTime
                            });
                            
                            // Also use end position if available
                            const flightEndTime = new Date(flight.end_time || flight.start_time).getTime();
                            if (flight.end_lat && flight.end_lon && flightEndTime <= endTime) {
                                positions.push({
                                    lat: flight.end_lat,
                                    lon: flight.end_lon,
                                    alt_baro: flight.max_alt_ft || 0,
                                    hex: flight.hex || flight.icao || null,
                                    timestamp: flightEndTime
                                });
                            }
                        }
                    } catch (err) {
                        continue;
                    }
                }
                console.log('[reception] Loaded', positions.length, 'positions from flights');
            } catch (err) {
                console.warn('Failed to load flights for reception data:', err.message);
            }
            }
            
            // Calculate bearing and altitude bands for each position
            const sectorMap = {};
            let maxRange = 0;
            
            // Only process if we have receiver coordinates
            if (typeof receiverLat !== 'number' || typeof receiverLon !== 'number') {
                console.warn('Receiver coordinates not available:', { receiverLat, receiverLon });
                // Return empty structure if we can't calculate
                return res.json({ 
                    sectors: {},
                    maxRange: 0,
                    positionCount: positions.length,
                    uniqueAircraft: new Set(positions.map(position => position.hex).filter(Boolean)).size,
                    startTime,
                    endTime,
                    earliestPosition: positions.reduce((earliest, position) =>
                        Number.isFinite(position.timestamp) ? Math.min(earliest, position.timestamp) : earliest, Infinity),
                    latestPosition: positions.reduce((latest, position) =>
                        Number.isFinite(position.timestamp) ? Math.max(latest, position.timestamp) : latest, -Infinity),
                    receiverLat,
                    receiverLon
                });
            }
            
            // Debug: Check first position structure
            if (positions.length > 0) {
                const firstPos = positions[0];
                console.log('[reception] First position fields:', Object.keys(firstPos).sort());
                console.log('[reception] First position sample:', JSON.stringify(firstPos).substring(0, 200));
            }
            
            for (const pos of positions) {
                const latitude = Number(pos.lat);
                const longitude = Number(pos.lon);
                // Skip invalid positions (missing lat/lon)
                if (!Number.isFinite(latitude) || !Number.isFinite(longitude)) {
                    continue;
                }
                
                // Handle both 'alt' (from aircraft cache) and 'alt_baro' (from flights)
                // If no altitude data, use a placeholder band instead of rejecting the position
                let altitude = Number(pos.alt ?? pos.alt_baro);
                if (!Number.isFinite(altitude) || altitude < 0) {
                    altitude = 0;
                }
                
                // Calculate bearing from receiver to aircraft
                const lat1 = receiverLat * Math.PI / 180;
                const lat2 = latitude * Math.PI / 180;
                const dLon = (longitude - receiverLon) * Math.PI / 180;
                const bearing = Math.atan2(Math.sin(dLon), Math.cos(lat1) * Math.tan(lat2) - Math.sin(lat1) * Math.cos(dLon)) * 180 / Math.PI;
                const normalizedBearing = (bearing + 360) % 360;
                
                // Round bearing to nearest 15° (sector)
                const sectorBearing = Math.floor(normalizedBearing / 15) * 15;
                
                // Altitude band (0-5000, 5000-10000, etc.)
                const altBand = Math.floor(altitude / 5000) * 5000;
                
                // Calculate slant range
                const R = 3440.065; // nm per radian
                const toRad = deg => deg * Math.PI / 180;
                const lat1_rad = toRad(receiverLat);
                const lat2_rad = toRad(latitude);
                const delta_lat = toRad(latitude - receiverLat);
                const delta_lon = toRad(longitude - receiverLon);
                const a = Math.min(1, Math.max(0,
                    Math.sin(delta_lat / 2) ** 2
                    + Math.cos(lat1_rad) * Math.cos(lat2_rad) * Math.sin(delta_lon / 2) ** 2
                ));
                const c = 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
                const horiz = R * c;
                const alt_nm = altitude / 6076.12;
                const slantRange = Math.sqrt(horiz ** 2 + alt_nm ** 2);
                
                const sectorKey = `${sectorBearing}_${altBand}`;
                if (!sectorMap[sectorKey]) {
                    sectorMap[sectorKey] = { bearing: sectorBearing, altBand, maxRange: 0, count: 0 };
                }
                sectorMap[sectorKey].maxRange = Math.max(sectorMap[sectorKey].maxRange, slantRange);
                sectorMap[sectorKey].count++;
                maxRange = Math.max(maxRange, slantRange);
            }
            
            res.json({ 
                sectors: sectorMap,
                maxRange,
                positionCount: positions.length,
                uniqueAircraft: new Set(positions.map(position => position.hex).filter(Boolean)).size,
                startTime,
                endTime,
                earliestPosition: positions.reduce((earliest, position) =>
                    Number.isFinite(position.timestamp) ? Math.min(earliest, position.timestamp) : earliest, Infinity),
                latestPosition: positions.reduce((latest, position) =>
                    Number.isFinite(position.timestamp) ? Math.max(latest, position.timestamp) : latest, -Infinity),
                receiverLat,
                receiverLon
            });
        } catch (error) {
            console.error('Error in reception-range endpoint:', error);
            // Return empty but valid structure on error
            res.json({ 
                sectors: {},
                maxRange: 0,
                positionCount: 0,
                uniqueAircraft: 0,
                startTime: null,
                endTime: null,
                earliestPosition: null,
                latestPosition: null,
                receiverLat: undefined,
                receiverLon: undefined
            });
        }
    });

    // --- Flights Endpoint ---
    // Track warnings we've logged during runtime to avoid repeated logs
    const warnSeenCalls = new Set();
    // --- /api/flights: flight files from S3, parsed once a minute ---
    // Building this used to take 30-50 s and hold the event loop most of that
    // time (a full airline-DB scan per flight for the manufacturer logo, an
    // O(n^2) findIndex per duplicate, no cache), which froze every other
    // request and the v2 socket. Now: one name->logo map per build, a
    // key->index map for duplicates, a yield after each file, and a 60 s cache
    // shared by concurrent requests. Live in-memory flights are merged per request.
    function makeFlightKey(flt) {
        const icao = (flt.icao || flt.hex || '').toLowerCase();
        const callsign = (flt.callsign || '').toUpperCase();
        const start = flt.start_time || flt.start_ts || '';
        const end = flt.end_time || flt.end_ts || '';
        const reg = (flt.registration || '').toUpperCase();
        return `${icao}|${callsign}|${start}|${end}|${reg}`;
    }
    const yieldLoop = () => new Promise(resolve => setImmediate(resolve));
    // Airline-DB entries by name (first wins), for manufacturer logos
    function manufacturerLogos(airlineDatabase) {
        const byName = new Map();
        if (airlineDatabase && typeof airlineDatabase === 'object') {
            for (const data of Object.values(airlineDatabase)) {
                if (data && typeof data === 'object' && data.name && !byName.has(data.name)) byName.set(data.name, data.logo);
            }
        }
        return byName;
    }
    const FLIGHTS_FILE_TTL_MS = 60 * 1000;
    const _flightsFileCache = new Map();     // hours -> { at, flights, index }
    const _flightsFileInflight = new Map();  // hours -> Promise

    async function buildFileFlights(hours, airlineDatabase, mfrLogos) {
        const timeCutoff = Date.now() - (hours * 60 * 60 * 1000);
        // Read more pages to ensure we get enough files for the time window
        const maxPages = Math.max(5, Math.ceil(hours / 24)); // At least 5 pages, more for longer windows
        const s3Files = await listS3Files(s3, writeBucket, 'flights/', 1000, maxPages);
        cache.s3Reads = (cache.s3Reads || 0) + 1;
        cache.lastRead = Date.now();
        cache.lastFlightsProcessing = Date.now();
        const flightFiles = (s3Files || []).filter(f =>
            f.Key && (f.Key.startsWith('flights/hourly/') || f.Key.startsWith('flights/daily/'))
        );

        const flights = [];
        const index = new Map();   // flight key -> position in flights
        for (const file of flightFiles) {
            try {
                const command = new GetObjectCommand({ Bucket: writeBucket, Key: file.Key });
                const response = await s3.send(command);
                const chunks = [];
                for await (const chunk of response.Body) {
                    chunks.push(chunk);
                }
                const body = Buffer.concat(chunks).toString('utf-8');
                const parsed = JSON.parse(body);

                for (const fl of parsed) {
                    const startTime = new Date(fl.start_time).getTime();
                    const endTime = new Date(fl.end_time).getTime();

                    // Include flights that were active during the time window
                    // (started before cutoff and ended after, OR started within window)
                    if (!(endTime > timeCutoff || startTime > timeCutoff)) continue;

                    // Enrich with airline name
                    const callsign = fl.callsign || '';
                    // Derive an airline code only when the callsign contains a leading 2- or 3-letter airline
                    // identifier (e.g., DAL123). Avoid using registrations/callsigns like N1234.
                    let airlineCode = '';
                    const m = callsign.match(/^([A-Z]{2,3})/i);
                    if (m) airlineCode = m[1].toUpperCase();
                    if (airlineCode && airlineDatabase && airlineDatabase[airlineCode]) {
                        const dbEntry = airlineDatabase[airlineCode];
                        fl.airline_code = airlineCode;
                        fl.airline_name = typeof dbEntry === 'string' ? dbEntry : (dbEntry.name || '');
                    } else {
                        // Don't set airline_code if we couldn't find a sensible mapping
                        fl.airline_code = undefined;
                        fl.airline_name = '';
                        // Log a warning once per unique callsign/code to help diagnostics
                        const key = `${callsign}|${airlineCode}`;
                        if ((callsign || airlineCode) && !warnSeenCalls.has(key)) {
                            warnSeenCalls.add(key);
                            console.warn(`[flights] callsign '${callsign}' parsed as '${airlineCode}' but no airline DB entry found; icao='${fl.icao || ''}', registration='${fl.registration || ''}'`);
                        }
                    }

                    // Enrich with aircraft database info if not already present
                    if (fl.icao && (!fl.registration || fl.registration === 'N/A' || !fl.type || fl.type === 'N/A')) {
                        const aircraftData = aircraftDB.lookup(fl.icao);
                        if (aircraftData) {
                            if (!fl.registration || fl.registration === 'N/A') {
                                fl.registration = aircraftData.registration || fl.registration;
                            }
                            if (!fl.type || fl.type === 'N/A') {
                                fl.type = aircraftData.typecode || fl.type;
                            }
                            // Add model info if available
                            if (aircraftData.model && !fl.aircraft_model) {
                                fl.aircraft_model = aircraftData.model;
                            }
                        }
                    }

                    // Enrich with type info (manufacturer, body type)
                    if (fl.type && fl.type !== 'N/A') {
                        const typeInfo = aircraftTypesDB.lookup(fl.type);
                        if (typeInfo) {
                            fl.manufacturer = typeInfo.manufacturer;
                            fl.bodyType = typeInfo.bodyType;
                            if (!fl.aircraft_model) {
                                fl.aircraft_model = typeInfo.model;
                            }
                        }
                    }
                    // If still missing registration, but the callsign looks like an FAA tail number
                    // use it as a registration so the frontend displays a tail instead of 'N/A'.
                    if ((!fl.registration || fl.registration === 'N/A') && fl.callsign && /^N\d{1,5}[A-Z]{0,2}$/i.test(fl.callsign)) {
                        fl.registration = fl.callsign.toUpperCase();
                    }

                    // Airline logo
                    if (airlineDatabase && airlineCode && airlineDatabase[airlineCode]) {
                        const airlineData = airlineDatabase[airlineCode];
                        if (airlineData && airlineData.logo) {
                            fl.airlineLogo = airlineData.logo;
                        }
                        // Warn if airline exists in DB but has no logo; help to identify missing assets
                        if ((!airlineData || !airlineData.logo) && !warnSeenCalls.has(`noLogo|${airlineCode}`)) {
                            warnSeenCalls.add(`noLogo|${airlineCode}`);
                            console.warn(`[flights] airline '${airlineCode}' found in DB but has no logo property; airlineName='${(airlineData && airlineData.name) || ''}'`);
                        }
                    }
                    // Manufacturer logo
                    if (fl.manufacturer && mfrLogos.has(fl.manufacturer)) {
                        fl.manufacturerLogo = mfrLogos.get(fl.manufacturer);
                    }

                    const key = makeFlightKey(fl);
                    const idx = index.get(key);
                    if (idx === undefined) {
                        index.set(key, flights.length);
                        flights.push(fl);
                    } else {
                        // Already have a record: prefer the one with the later end_time
                        const existingEnd = flights[idx].end_time ? new Date(flights[idx].end_time).getTime() : 0;
                        const newEnd = fl.end_time ? new Date(fl.end_time).getTime() : 0;
                        if (newEnd > existingEnd) flights[idx] = fl;
                    }
                }
            } catch (err) {
                console.warn(`Failed to read flight file ${file.Key}:`, err.message);
            }
            await yieldLoop();   // let other requests (and v2 socket ticks) run between files
        }
        return { at: Date.now(), flights, index };
    }

    function getFileFlights(hours, airlineDatabase, mfrLogos) {
        const hit = _flightsFileCache.get(hours);
        if (hit && Date.now() - hit.at < FLIGHTS_FILE_TTL_MS) return Promise.resolve(hit);
        if (_flightsFileInflight.has(hours)) return _flightsFileInflight.get(hours);
        const p = buildFileFlights(hours, airlineDatabase, mfrLogos)
            .then(result => { _flightsFileCache.set(hours, result); return result; })
            .finally(() => _flightsFileInflight.delete(hours));
        _flightsFileInflight.set(hours, p);
        return p;
    }

    app.get('/api/flights', {
        summary: 'Completed and active flights in a time window (S3 flight files, cached 60 s, plus live flights)',
        tags: ['flights'],
        query: { window: 'e.g. 24h (default) or 7d', gap: 'minutes since last seen that still count as active (default 5)' },
        example: { flights: [{ icao: 'a1b2c3', callsign: 'DAL123', start_time: '...', end_time: '...' }], active: [] },
    }, async (req, res) => {
        try {
            const windowStr = req.query.window || '24h';
            let hours = 24;
            if (windowStr.endsWith('h')) {
                hours = parseInt(windowStr.slice(0, -1), 10);
            } else if (windowStr.endsWith('d')) {
                hours = parseInt(windowStr.slice(0, -1), 10) * 24;
            }
            if (!Number.isFinite(hours) || hours < 1) hours = 24;

            // Load airline database for enrichment; allow overriding via opts (useful for tests)
            const airlineDatabase = (opts && opts.airlineDB) ? opts.airlineDB : await getAirlineDatabase(s3, readBucket);
            const mfrLogos = manufacturerLogos(airlineDatabase);

            const base = await getFileFlights(hours, airlineDatabase, mfrLogos);
            // Per-request copies: the live merge below replaces entries
            const allFlights = base.flights.slice();
            const seenFlightKeys = new Map(base.index);   // flight key -> position in allFlights
            
            const gapMinutes = parseInt(req.query.gap || '5', 10);
            const gapMs = gapMinutes * 60 * 1000;
            const now = Date.now();
            
            // (active/completed are split after the live merge below)
            const active = [];
            const completed = [];
            const mfrLogoFor = name => (mfrLogos.has(name) ? mfrLogos.get(name) : undefined);

            if (getInMemoryState) {
                const state = getInMemoryState();
                const liveFlights = Object.values(state.activeFlights || {});
                
                // Enrich live flights with aircraft database
                for (const fl of liveFlights) {
                    if (fl.icao && (!fl.registration || fl.registration === 'N/A' || !fl.type || fl.type === 'N/A')) {
                        const aircraftData = aircraftDB.lookup(fl.icao);
                        if (aircraftData) {
                            if (!fl.registration || fl.registration === 'N/A') {
                                fl.registration = aircraftData.registration || fl.registration;
                            }
                            if (!fl.type || fl.type === 'N/A') {
                                fl.type = aircraftData.typecode || fl.type;
                            }
                            if (aircraftData.model && !fl.aircraft_model) {
                                fl.aircraft_model = aircraftData.model;
                            }
                        }
                    }
                    // Enrich with airline name/logo and type info, same as file-based
                    // flights above — live flights previously skipped this, so active
                    // flights (and any file flights they replaced) had no logos.
                    {
                        const callsign = fl.callsign || '';
                        let airlineCode = (fl.airline_code || '').toUpperCase();
                        if (!airlineCode) {
                            const m = callsign.match(/^([A-Z]{2,3})/i);
                            if (m) airlineCode = m[1].toUpperCase();
                        }
                        if (airlineCode && airlineDatabase && airlineDatabase[airlineCode]) {
                            const airlineData = airlineDatabase[airlineCode];
                            fl.airline_code = airlineCode;
                            if (!fl.airline_name) {
                                fl.airline_name = typeof airlineData === 'string' ? airlineData : (airlineData.name || '');
                            }
                            if (airlineData && airlineData.logo && !fl.airlineLogo) {
                                fl.airlineLogo = airlineData.logo;
                            }
                        }
                        if (fl.type && fl.type !== 'N/A') {
                            const typeInfo = aircraftTypesDB.lookup(fl.type);
                            if (typeInfo) {
                                if (!fl.manufacturer) fl.manufacturer = typeInfo.manufacturer;
                                if (!fl.bodyType) fl.bodyType = typeInfo.bodyType;
                                if (!fl.aircraft_model) fl.aircraft_model = typeInfo.model;
                            }
                        }
                        if (fl.manufacturer && !fl.manufacturerLogo && mfrLogos.has(fl.manufacturer)) {
                            fl.manufacturerLogo = mfrLogoFor(fl.manufacturer);
                        }
                    }
                    const key = makeFlightKey(fl);
                    const idx = seenFlightKeys.get(key);
                    if (idx !== undefined) {
                        // If the live flight is more recent (end_time later or ongoing), replace
                        const existing = allFlights[idx];
                        const existingEnd = existing && existing.end_time ? new Date(existing.end_time).getTime() : 0;
                        const newEnd = fl && fl.end_time ? new Date(fl.end_time).getTime() : Date.now();
                        if (newEnd >= existingEnd) allFlights[idx] = fl;
                    } else {
                        seenFlightKeys.set(key, allFlights.length);
                        allFlights.push(fl);
                    }
                    // If still missing registration, but the callsign looks like an FAA tail number
                    // (starts with 'N' and follows N-number pattern), use it as registration so the
                    // frontend always has a tail number value to display.
                    if ((!fl.registration || fl.registration === 'N/A') && fl.callsign && /^N\d{1,5}[A-Z]{0,2}$/i.test(fl.callsign)) {
                        fl.registration = fl.callsign.toUpperCase();
                    }
                }
                
                // liveFlights were added to allFlights and handled in the loop above; no need to push again
            }

            // Recompute active/completed after merging live (in-memory) flights into allFlights.
            // Previously active/completed were computed before merging live flights, which could
            // cause active flights to be omitted from the response. Recompute here to ensure
            // the merged live flights are classified correctly.
            active.length = 0;
            completed.length = 0;
            for (const fl of allFlights) {
                if (!fl.end_time) {
                    active.push(fl);
                    continue;
                }
                const endTime = new Date(fl.end_time).getTime();
                if (isNaN(endTime)) {
                    active.push(fl);
                } else if (now - endTime <= gapMs) {
                    active.push(fl);
                } else {
                    completed.push(fl);
                }
            }

            completed.sort((a, b) => new Date(b.start_time) - new Date(a.start_time));
            active.sort((a, b) => new Date(b.start_time) - new Date(a.start_time));

            res.json({ flights: completed, active });
        } catch (error) {
            console.error('Error in flights endpoint:', error);
            res.status(500).json({ flights: [], active: [], error: error.message });
        }
    });

    // --- Airline Stats Endpoint ---
    app.get('/api/airline-stats', async (req, res) => {
        try {
            const windowStr = req.query.window || '1h';
            let hours = 1;
            if (windowStr.endsWith('h')) {
                hours = parseInt(windowStr.slice(0, -1), 10);
            } else if (windowStr.endsWith('d')) {
                hours = parseInt(windowStr.slice(0, -1), 10) * 24;
            }
            
            const cacheKey = `airline_${hours}h`;
            if (cache.airlineStats && cache.airlineStats[cacheKey]) {
                return res.json(cache.airlineStats[cacheKey]);
            }
            
            const statsData = await computeAirlineStatsData(s3, readBucket, writeBucket, windowStr);
            
            // Check active flights and update lastSeen to now for airlines with current activity
            const inMemoryState = getInMemoryState();
            const activeFlights = inMemoryState?.activeFlights || {};
            const now = Date.now();
            
            // Build map of airline codes to airline names from statsData
            const airlineCodeToName = {};
            for (const [airlineName, stats] of Object.entries(statsData.byAirline || {})) {
                if (stats.code) {
                    airlineCodeToName[stats.code] = airlineName;
                }
            }
            
            // Check which airlines have active flights right now
            const activeAirlineCodes = new Set();
            for (const flight of Object.values(activeFlights)) {
                if (flight.callsign && flight.callsign.length >= 3) {
                    const airlineCode = flight.callsign.substring(0, 3).toUpperCase();
                    // Filter out N-numbers (tail numbers start with N)
                    if (!airlineCode.startsWith('N')) {
                        activeAirlineCodes.add(airlineCode);
                    }
                }
            }
            
            // Update lastSeen to now for airlines with active flights
            for (const [airlineName, stats] of Object.entries(statsData.byAirline || {})) {
                if (stats.code && activeAirlineCodes.has(stats.code)) {
                    stats.lastSeen = now;
                }
            }
            
            // Wrap in expected structure for UI
            const data = {
                minute: { byAirline: {} },
                hourly: { byAirline: statsData.byAirline || {} },
                memory: { byAirline: {} }
            };
            
            if (!cache.airlineStats) cache.airlineStats = {};
            cache.airlineStats[cacheKey] = data;
            cache.lastAirlinesProcessing = Date.now();
            
            res.json(data);
        } catch (error) {
            console.error('Error computing airline stats:', error);
            res.status(500).json({ error: 'Failed to compute airline statistics' });
        }
    });

    // --- Squawk Transitions Endpoint ---
    // The look-back of ?hours=N or ?window=Nh / Nd; 10 minutes when neither is given.
    function squawkWindowHours(query) {
        if (query.hours) return parseInt(query.hours, 10);
        const windowParam = query.window;
        if (windowParam && windowParam.endsWith('h')) return parseInt(windowParam.slice(0, -1), 10);
        if (windowParam && windowParam.endsWith('d')) return parseInt(windowParam.slice(0, -1), 10) * 24;
        return 0.1667;
    }

    app.get('/api/squawk-transitions', async (req, res) => {
        try {
            let startTime, endTime, hours;
            
            console.log('[squawk-api] Request params:', req.query);
            // Cached squawk results expire after this long; previously entries
            // were cached forever, so new transitions never appeared without a restart.
            const SQUAWK_CACHE_TTL_MS = 60 * 1000;
            const getCached = (key) => {
                const entry = cache.squawkTransitions && cache.squawkTransitions[key];
                if (entry && entry.ts && (Date.now() - entry.ts) < SQUAWK_CACHE_TTL_MS) return entry.data;
                return null;
            };
            const setCached = (key, data) => {
                if (!cache.squawkTransitions) cache.squawkTransitions = {};
                cache.squawkTransitions[key] = { ts: Date.now(), data };
            };
            
            // In-memory squawk transitions fast path — avoids S3 scan when data is already in RAM
            const inMemoryTransitions = (() => {
                try { return (getInMemoryState && getInMemoryState().squawkTransitions) || []; } catch { return []; }
            })();
            const state = getInMemoryState ? getInMemoryState() : {};
            const now = Date.now();
            // Live transitions exist from process start (serverStart can be restored from the state file)
            const liveFrom = state.processStart || state.serverStart;
            const liveStart = Math.max(liveFrom || now, now - 7 * 24 * 60 * 60 * 1000);
            const mergeLive = (data, start, end) => {
                if (!state.serverStart || !Array.isArray(state.squawkTransitions)) return data;
                const historical = (data.transitions || []).filter(t => t.timestamp < liveStart);
                const live = state.squawkTransitions.filter(t =>
                    t.timestamp >= Math.max(start, liveStart) && t.timestamp <= end);
                const transitions = historical.concat(live).sort((a, b) => b.timestamp - a.timestamp);
                return { ...data, transitions, totalTransitions: transitions.length };
            };

            // FAA FDPS mode: live transitions only. Stored history comes from earlier sources
            // (simulator or receiver) and would be mixed with FDPS codes, which change only when
            // ATC reassigns them. source 'live' and liveSince (server start) tell the page.
            if (liveProvider() === 'fdps') {
                const range = req.query.startTime && req.query.endTime
                    ? { start: parseInt(req.query.startTime, 10), end: parseInt(req.query.endTime, 10) }
                    : { start: now - squawkWindowHours(req.query) * 60 * 60 * 1000, end: now };
                const transitions = inMemoryTransitions
                    .filter(t => t.timestamp >= range.start && t.timestamp <= range.end)
                    .sort((a, b) => b.timestamp - a.timestamp);
                return res.json({ transitions, totalTransitions: transitions.length, source: 'live', liveSince: liveFrom || null });
            }

            // Check if time range parameters are provided
            if (req.query.startTime && req.query.endTime) {
                startTime = parseInt(req.query.startTime, 10);
                endTime = parseInt(req.query.endTime, 10);
                hours = Math.round((endTime - startTime) / (60 * 60 * 1000));

                console.log('[squawk-api] Using time range:', new Date(startTime).toISOString(), 'to', new Date(endTime).toISOString());

                // Serve from in-memory if it covers the range (server start is before startTime)
                if (state.serverStart && liveStart <= startTime && Array.isArray(state.squawkTransitions)) {
                    const filtered = inMemoryTransitions.filter(t => t.timestamp >= startTime && t.timestamp <= endTime);
                    const result = { transitions: filtered, totalTransitions: filtered.length };
                    return res.json(result);
                }

                const cacheKey = `${startTime}-${endTime}`;
                const cached = getCached(cacheKey);
                if (cached) return res.json(mergeLive(cached, startTime, endTime));

                // Use writeBucket since that's where current aircraft log files are stored
                const data = await computeSquawkTransitionsDataByTimeRange(s3, writeBucket, startTime, endTime, 'both');
                setCached(cacheKey, data);
                cache.lastSquawksProcessing = Date.now();

                return res.json(mergeLive(data, startTime, endTime));
            } else {
                // Fallback to hours parameter for backward compatibility
                hours = squawkWindowHours(req.query);

                // Snapshot logs can miss short-lived codes. Use live observations
                // for the period covered by this server, and snapshots before it.
                const cutoff = now - hours * 60 * 60 * 1000;
                const cacheKey = `h${hours}`;
                const cached = getCached(cacheKey);
                if (cached) return res.json(mergeLive(cached, cutoff, now));
                
                // Use writeBucket since that's where current aircraft log files are stored
                const data = await computeSquawkTransitionsData(s3, writeBucket, hours, 'both');
                setCached(cacheKey, data);
                cache.lastSquawksProcessing = Date.now();
                
                return res.json(mergeLive(data, cutoff, now));
            }
        } catch (error) {
            console.error('Error computing squawk transitions:', error);
            // Return default structure on error instead of error object
            res.json({ 
                transitions: [],
                totalTransitions: 0
            });
        }
    });

    // --- Historical Stats Endpoint ---
    app.get('/api/historical-stats', async (req, res) => {
        try {
            let hours = parseInt(req.query.hours || '168', 10);
            const resolution = parseInt(req.query.resolution || '60', 10);
            let startTime = null;
            let endTime = null;
            
            // Support time range query (startTime and endTime in milliseconds)
            if (req.query.startTime && req.query.endTime) {
                startTime = parseInt(req.query.startTime, 10);
                endTime = parseInt(req.query.endTime, 10);
                hours = Math.ceil((endTime - startTime) / (60 * 60 * 1000));
            }
            
            const cacheKey = `h${hours}_r${resolution}`;
            let data = cache.historicalStats && cache.historicalStats[cacheKey] ? cache.historicalStats[cacheKey] : null;
            
            if (!data) {
                data = await computeHistoricalStatsData(s3, readBucket, hours, resolution, getInMemoryState, startTime, endTime);
                if (!cache.historicalStats) cache.historicalStats = {};
                cache.historicalStats[cacheKey] = data;
                cache.lastPositionsProcessing = Date.now();
            }
            
            // If time range was specified, filter the time series to only include that range
            if (startTime && endTime && data.timeSeries) {
                const filtered = {
                    ...data,
                    timeSeries: data.timeSeries.filter(point => {
                        const pointTime = new Date(point.timestamp).getTime();
                        return pointTime >= startTime && pointTime <= endTime;
                    })
                };
                return res.json(filtered);
            }
            
            res.json(data);
        } catch (error) {
            console.error('Error computing historical stats:', error);
            res.status(500).json({ error: 'Failed to compute historical statistics' });
        }
    });

    // --- Restart Endpoint ---
    // Secure restart endpoint used by CI. Requires `RESTART_API_TOKEN` to be set in the server environment.
    // Accepts Authorization: Bearer <token> or X-Restart-Token header or JSON body { token: '<token>' }
    app.post('/api/restart', (req, res) => {
        try {
            const expectedToken = process.env.RESTART_API_TOKEN || '';
            if (!expectedToken) {
                logger.warn('[restart] Restart endpoint disabled: no RESTART_API_TOKEN set');
                return res.status(403).json({ error: 'Restart endpoint disabled on this server' });
            }

            const authHeader = (req.headers && req.headers.authorization) ? req.headers.authorization : '';
            logger.info('[restart] authHeader=' + authHeader);
            let providedToken = '';
            if (authHeader.toLowerCase().startsWith('bearer ')) {
                providedToken = authHeader.substring(7).trim();
            }
            if (!providedToken && req.headers['x-restart-token']) {
                providedToken = req.headers['x-restart-token'];
            }
            if (!providedToken && req.body && req.body.token) {
                providedToken = req.body.token;
            }

            if (!providedToken) {
                logger.warn('[restart] Missing restart token in request');
                return res.status(401).json({ error: 'Missing token' });
            }
            if (providedToken !== expectedToken) {
                logger.warn('[restart] Invalid restart token');
                return res.status(403).json({ error: 'Invalid token' });
            }

            // Authorized - perform restart
            res.json({ message: 'Server restarting (authorized) ...' });
            logger.info('[restart] Authorized restart triggered via API');

            // In test environment do not actually spawn or exit - just confirm authorization
            if (process.env.NODE_ENV === 'test') {
                logger.info('[restart] Test environment: simulated restart (no spawn)');
                return; // don't spawn or exit in tests
            }

            const { spawn } = require('child_process');
            const path = require('path');
            setTimeout(() => {
                const scriptPath = path.join(__dirname, '..', 'restart-server.ps1');
                // Execute PowerShell script in detached mode (cross-platform scripts may be chosen based on platform)
                if (process.platform === 'win32') {
                    const child = spawn('powershell.exe', ['-ExecutionPolicy', 'Bypass', '-File', scriptPath], { detached: true, stdio: 'ignore' });
                    child.unref();
                } else {
                    // Try bash restart script on unix-like
                    const scriptPathUnix = path.join(__dirname, '..', 'restart-server.sh');
                    const child = spawn('bash', [scriptPathUnix], { detached: true, stdio: 'ignore' });
                    child.unref();
                }
                setTimeout(() => process.exit(0), 500);
            }, 1000);
        } catch (err) {
            logger.error('[restart] Error while handling restart request:', err);
            console.error('[restart] Error stack:', err && err.stack);
            res.status(500).json({ error: 'Failed to trigger restart' });
        }
    });

    // --- Simulator restart ---
    const SIM_DOWN = { 503: 'Simulator unreachable' };
    app.post('/api/sim/restart', {
        summary: 'Save simulator state and restart the simulator process (same arguments)',
        tags: ['simulator'],
        example: { ok: true, message: 'Simulator restarting' },
        responses: SIM_DOWN,
    }, async (req, res) => {
        try {
            const upstream = await simFetch('http://localhost:8080/api/restart', { method: 'POST', timeout: 5000 });
            if (!upstream.ok) return res.status(upstream.status).json({ error: 'Simulator rejected restart' });
            res.json({ ok: true, message: 'Simulator restarting' });
        } catch (err) {
            res.status(503).json({ error: 'Simulator unreachable', detail: err.message });
        }
    });

    // --- Simulator flight insertion ---
    // Body is passed straight to the sim's POST /data/flights; see
    // Simulation.insert_flights in tools/piaware-simulator.py for the format.
    app.post('/api/sim/flights', {
        summary: 'Insert simulator flights (passed straight to the simulator\'s POST /data/flights)',
        description: 'Body: one flight, a list, or {flights: [...]}; at most 1000 per request. Fields: dst (required), dep, count, '
            + 'lat/lon or min_nm/max_nm/spread_deg, alt or alt_min/alt_max, gs, phase (descend | cruise | departure), '
            + 'sid/star (required for departure), airborne_s, flight/hex/squawk (count 1 only). An item goes in whole or not at all.',
        tags: ['simulator'],
        body: { flights: [{ dst: 'CYYZ', dep: 'KORD', count: 3 }, { dep: 'CYVR', dst: 'KSEA', phase: 'departure' }] },
        example: { inserted: 4, flights: [{ hex: 'a1b2c3', flight: 'UAL123', dep: 'KORD', dst: 'CYYZ', phase: 'descend' }], errors: [] },
        responses: { 400: 'Nothing inserted; see errors[]', ...SIM_DOWN },
    }, async (req, res) => {
        try {
            const upstream = await simFetch('http://localhost:8080/data/flights', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(req.body ?? {}),
                timeout: 15000,
            });
            const body = await upstream.json().catch(() => ({ error: 'Simulator sent no JSON' }));
            res.status(upstream.status).json(body);
        } catch (err) {
            res.status(503).json({ error: 'Simulator unreachable', detail: err.message });
        }
    });

    // --- Divert an airborne simulator flight ---
    const HEX_RE = /^[0-9a-f]{6}$/;
    app.get('/api/sim/divert/:hex', {
        summary: 'Divert choices for an airborne simulator flight: routes, STAR entries and runways at a new destination',
        description: 'Without ?dst, returns just the flight. With ?dst=ICAO: routes (origin = the filed route from the '
            + 'airport it took off from, joined ahead of the aircraft; direct = from present position), every STAR with '
            + 'its entries (transition and entry fix, distance; the one the sim would pick is recommended), and every '
            + 'runway end with wind_off_deg, headwind_pct and favorable (within 60° of the wind: landing into the wind).',
        tags: ['simulator'],
        params: { hex: 'aircraft hex, e.g. a40bf2' },
        query: { dst: 'new destination ICAO, e.g. KMDW' },
        example: { flight: { hex: 'a40bf2', flight: 'SWA2654', dep: 'KSFO', dst: 'KORD' }, dst: { icao: 'KMDW', wind_from: 271 },
            routes: [{ mode: 'origin', available: true, waypoints: [{ id: 'SOLUM' }] }, { mode: 'direct', available: true }],
            stars: [{ name: 'ENDEE8', recommended: true, entries: [{ transition: 'EDENS', fix: 'EDENS', dist_nm: 170 }] }],
            runways: [{ id: '31L', crs: 314, favorable: true, in_use: false, headwind_pct: 73 }],
            recommended: { star: 'ENDEE8', transition: 'EDENS', runway: '31L' } },
        responses: { 400: 'Bad hex or airport', 404: 'No airborne IFR flight with that hex', ...SIM_DOWN },
    }, async (req, res) => {
        const hex = String(req.params.hex).toLowerCase();
        if (!HEX_RE.test(hex)) return res.status(400).json({ error: 'Bad hex' });
        const dst = req.query.dst ? String(req.query.dst).toUpperCase() : '';
        if (dst && !/^[A-Z0-9]{3,4}$/.test(dst)) return res.status(400).json({ error: 'Bad airport code' });
        try {
            const upstream = await simFetch(`http://localhost:8080/data/divert/${hex}${dst ? `?dst=${dst}` : ''}`, { timeout: 10000 });
            const body = await upstream.json().catch(() => ({ error: 'Simulator sent no JSON (restart it to load divert support?)' }));
            res.status(upstream.status).json(body);
        } catch (err) {
            res.status(503).json({ error: 'Simulator unreachable', detail: err.message });
        }
    });
    app.post('/api/sim/send-to-fix/:hex', {
        summary: 'Send an airborne IFR aircraft to a fix while retaining the remaining flight plan',
        tags: ['simulator'],
        params: { hex: 'aircraft hex' },
        body: { fix: 'JUDDI', lat: 38.75936, lon: -86.44017 },
        responses: { 400: 'Bad fix or body', 404: 'No airborne IFR flight', ...SIM_DOWN },
    }, async (req, res) => {
        const hex = String(req.params.hex).toLowerCase();
        if (!HEX_RE.test(hex)) return res.status(400).json({ error: 'Bad hex' });
        try {
            const upstream = await simFetch(`http://localhost:8080/data/send-to-fix/${hex}`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(req.body ?? {}),
                timeout: 10000,
            });
            const body = await upstream.json().catch(() => ({ error: 'Simulator sent no JSON' }));
            res.status(upstream.status).json(body);
        } catch (err) {
            res.status(503).json({ error: 'Simulator unreachable', detail: err.message });
        }
    });
    app.post('/api/sim/divert/:hex', {
        summary: 'Divert an airborne simulator flight to a new destination',
        description: 'Body: dst (required); route: origin (filed route from its departure airport, joined ahead) or direct '
            + '(default); star and transition (a STAR entry; omit for the sim\'s pick); runway (an ILS runway end, may be one '
            + 'the airport is not landing on; omit to take the runway in use); reason (120 chars). Aircraft on an approach '
            + 'break off; a far destination sends it back up to cruise.',
        tags: ['simulator'],
        params: { hex: 'aircraft hex' },
        body: { dst: 'KMDW', route: 'direct', star: 'ENDEE8', transition: 'EDENS', runway: '31L', reason: 'weather at KORD' },
        example: { hex: 'a40bf2', flight: 'SWA2654', from: 'KORD', dst: 'KMDW', route: 'direct', star: 'ENDEE8',
            transition: 'EDENS', runway: '31L', dist_nm: 412, waypoints: ['EDENS', 'ENDEE'] },
        responses: { 400: 'Bad divert; {error}', 404: 'No airborne IFR flight with that hex', ...SIM_DOWN },
    }, async (req, res) => {
        const hex = String(req.params.hex).toLowerCase();
        if (!HEX_RE.test(hex)) return res.status(400).json({ error: 'Bad hex' });
        try {
            const upstream = await simFetch(`http://localhost:8080/data/divert/${hex}`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(req.body ?? {}),
                timeout: 10000,
            });
            const body = await upstream.json().catch(() => ({ error: 'Simulator sent no JSON (restart it to load divert support?)' }));
            res.status(upstream.status).json(body);
        } catch (err) {
            res.status(503).json({ error: 'Simulator unreachable', detail: err.message });
        }
    });

    // --- Airport name lookup ---
    const airportNames = (() => {
        let names = {};
        try { names = { ...require('../tools/airport-names.json') }; } catch { /* none */ }
        // Canadian and international airports come from their own files
        // (FAA name data is US-only)
        for (const file of ['../tools/airports-canada.json', '../tools/airports-intl.json']) {
            try {
                const extra = require(file).airports || {};
                for (const [icao, a] of Object.entries(extra)) if (a.name && !names[icao]) names[icao] = a.name;
            } catch { /* none */ }
        }
        return names;
    })();
    // --- Runway open/close commands ---
    app.get('/api/sim/runways/:icao', {
        summary: 'Runway status at a simulator airport: landing runways, closures, approach overrides',
        tags: ['simulator'],
        params: { icao: 'airport ICAO, e.g. KORD' },
        example: { icao: 'KORD', airport_closed: false, landing_rwys: ['27L', '27R'], normal_landing_rwys: ['27L', '27R'] },
        responses: { 400: 'Bad airport code', 404: 'No runway data for that airport', ...SIM_DOWN },
    }, async (req, res) => {
        const icao = String(req.params.icao).toUpperCase();
        if (!/^[A-Z0-9]{3,4}$/.test(icao)) return res.status(400).json({ error: 'Bad airport code' });
        try {
            const upstream = await simFetch(`http://localhost:8080/data/runways/${icao}`, { timeout: 10000 });
            if (upstream.status === 404) return res.status(404).json({ error: 'No runway data for that airport' });
            if (!upstream.ok) return res.status(upstream.status).json({ error: 'Simulator error' });
            res.json(await upstream.json());
        } catch (err) {
            res.status(503).json({ error: 'Simulator unreachable', detail: err.message });
        }
    });
    app.post('/api/sim/runways', {
        summary: 'Open or close a runway, switch its approach on/off, or open/close a STAR',
        description: 'action: open | close | approach_on | approach_off | approach_reset (with runway); '
            + 'approach_move (with runway and to): cancel arrival clearances for runway and re-clear its arrivals to '
            + '`to`, another arrival runway (aircraft on the localizer go around and rejoin `to`); or '
            + 'star_open | star_close (with star, e.g. "ESSPO5"). Closing a runway sends aircraft on that approach around '
            + 'and re-assigns the rest next tick. A closed STAR is not given to new arrivals; the last open STAR serving '
            + 'the runways in use cannot be closed. GET /api/sim/runways/:icao lists the STARs under stars.list. '
            + 'reason is optional (120 chars).',
        tags: ['simulator'],
        body: { airport: 'KORD', runway: '27L', action: 'close', reason: 'snow removal' },
        responses: { 400: 'Bad command; {error}', ...SIM_DOWN },
    }, async (req, res) => {
        try {
            const upstream = await simFetch('http://localhost:8080/data/runways', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(req.body ?? {}),
                timeout: 10000,
            });
            const body = await upstream.json().catch(() => ({ error: 'Simulator sent no JSON' }));
            res.status(upstream.status).json(body);
        } catch (err) {
            res.status(503).json({ error: 'Simulator unreachable', detail: err.message });
        }
    });

    // --- Landing spacing (seconds or nautical miles) ---
    app.get('/api/sim/spacing', {
        summary: 'Landing spacing in force: seconds between landings on a runway, or miles on final',
        tags: ['simulator'],
        example: { mode: 'nm', value: 3, sep_s: 67.5, go_around_below_s: 30, nm_equivalent: 3, landings_per_hr_per_runway: 53.3 },
        responses: { ...SIM_DOWN },
    }, async (req, res) => {
        try {
            const upstream = await simFetch('http://localhost:8080/data/spacing', { timeout: 10000 });
            if (!upstream.ok) return res.status(upstream.status).json({ error: 'Simulator error (restart it to load spacing support?)' });
            res.json(await upstream.json());
        } catch (err) {
            res.status(503).json({ error: 'Simulator unreachable', detail: err.message });
        }
    });
    app.post('/api/sim/spacing', {
        summary: 'Set landing spacing as seconds or nautical miles',
        description: 'Body {"seconds": 75} (30-600) or {"nm": 3} (1.5-15), or {"mode": "seconds"|"nm", "value": n}. '
            + 'Miles are converted to the time an arrival takes to fly that far on final (200 kt beyond 3 nm, '
            + '160 kt inside), so 3 nm = 67.5 s and 2.5 nm = 56 s. Applies to every runway at once: sequencing, '
            + 'hold releases and the touchdown check. Saved with the simulator state.',
        tags: ['simulator'],
        body: { nm: 3 },
        responses: { 400: 'Bad value; {error}', ...SIM_DOWN },
    }, async (req, res) => {
        try {
            const upstream = await simFetch('http://localhost:8080/data/spacing', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(req.body ?? {}),
                timeout: 10000,
            });
            const body = await upstream.json().catch(() => ({ error: 'Simulator sent no JSON (restart it to load spacing support?)' }));
            res.status(upstream.status).json(body);
        } catch (err) {
            res.status(503).json({ error: 'Simulator unreachable', detail: err.message });
        }
    });

    // --- Approach speeds: ILS min/max and landing speed ---
    app.get('/api/sim/speeds', {
        summary: 'Approach speeds in force: ILS minimum and maximum, and landing speed (knots)',
        tags: ['simulator'],
        example: { ils_min_kt: 160, ils_max_kt: 200, landing_kt: 160 },
        responses: { ...SIM_DOWN },
    }, async (req, res) => {
        try {
            const upstream = await simFetch('http://localhost:8080/data/speeds', { timeout: 10000 });
            if (!upstream.ok) return res.status(upstream.status).json({ error: 'Simulator error (restart it to load speed support?)' });
            res.json(await upstream.json());
        } catch (err) {
            res.status(503).json({ error: 'Simulator unreachable', detail: err.message });
        }
    });
    app.post('/api/sim/speeds', {
        summary: 'Set ILS minimum/maximum and landing speed',
        description: 'Body with any of ils_max_kt (140-250: speed on the localizer until 3 nm out), '
            + 'ils_min_kt (120-250: slowest ATC may slow an aircraft on the localizer for spacing) and '
            + 'landing_kt (100-200: speed inside 3 nm through touchdown). Must keep landing <= ILS min <= ILS max. '
            + 'Applies to every airport. Spacing set in nm is re-converted to seconds at the new speeds. Saved with the simulator state.',
        tags: ['simulator'],
        body: { ils_min_kt: 150, ils_max_kt: 180, landing_kt: 140 },
        responses: { 400: 'Bad value; {error}', ...SIM_DOWN },
    }, async (req, res) => {
        try {
            const upstream = await simFetch('http://localhost:8080/data/speeds', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(req.body ?? {}),
                timeout: 10000,
            });
            const body = await upstream.json().catch(() => ({ error: 'Simulator sent no JSON (restart it to load speed support?)' }));
            res.status(upstream.status).json(body);
        } catch (err) {
            res.status(503).json({ error: 'Simulator unreachable', detail: err.message });
        }
    });

    // Sim airports (for pickers), with names merged in
    app.get('/api/sim/airports', {
        summary: 'Simulator airports with names merged in (for pickers)',
        tags: ['simulator'],
        example: { airports: [{ icao: 'KORD', name: 'Chicago O\'Hare Intl', lat: 41.9742, lon: -87.9073, kind: 'ifr', elev: 668, landing_rwys: ['27L', '27R'] }] },
        responses: SIM_DOWN,
    }, async (req, res) => {
        try {
            const upstream = await simFetch('http://localhost:8080/data/airports', { timeout: 10000 });
            if (!upstream.ok) return res.status(upstream.status).json({ error: 'Simulator error' });
            const data = await upstream.json();
            for (const a of data.airports || []) a.name = airportNames[a.icao] || null;
            res.json(data);
        } catch (err) {
            res.status(503).json({ error: 'Simulator unreachable', detail: err.message });
        }
    });

    // Current arrival load at one airport
    app.get('/api/sim/airport/:icao/load', {
        summary: 'Arrival load at one simulator airport, per runway: inbound, approach, holding, landed in 15/60 min',
        tags: ['simulator'],
        params: { icao: 'airport ICAO' },
        responses: { 400: 'Bad airport code', 404: 'Unknown airport', ...SIM_DOWN },
    }, async (req, res) => {
        const icao = String(req.params.icao).toUpperCase();
        if (!/^[A-Z0-9]{3,4}$/.test(icao)) return res.status(400).json({ error: 'Bad airport code' });
        try {
            const upstream = await simFetch(`http://localhost:8080/data/airport/${icao}/load`, { timeout: 10000 });
            if (upstream.status === 404) return res.status(404).json({ error: 'Unknown airport' });
            if (!upstream.ok) return res.status(upstream.status).json({ error: 'Simulator error' });
            const data = await upstream.json();
            data.name = airportNames[icao] || null;
            res.json(data);
        } catch (err) {
            res.status(503).json({ error: 'Simulator unreachable', detail: err.message });
        }
    });

    app.get('/api/airport/:icao', {
        summary: 'Airport name lookup (FAA names plus Canadian airports)',
        tags: ['reference'],
        params: { icao: 'airport ICAO' },
        example: { icao: 'KORD', name: 'Chicago O\'Hare Intl' },
        responses: { 404: 'Unknown airport' },
    }, (req, res) => {
        const icao = req.params.icao.toUpperCase();
        const name = airportNames[icao];
        if (!name) return res.status(404).json({ error: 'Unknown airport' });
        res.json({ icao, name });
    });

    // --- Simulator all-flightplans feed ---
    // Served from Node's in-memory cache; also triggers background warm-up for
    // any visible aircraft not yet cached, so the board fills in over time.
    // Sim incidents (conflicts, go-arounds, off-airport landings).
    // Query params pass through: since, type, airport, flight, limit.
    app.get('/api/incidents', {
        summary: 'Simulator incidents, newest first, with per-type counts',
        tags: ['simulator'],
        query: {
            since: 'sim-clock epoch seconds; only incidents at or after this',
            type: 'comma list: conflict, separation, go_around, off_airport_landing',
            airport: 'ICAO; matches dep or dst',
            flight: 'callsign; matches either aircraft',
            limit: 'max records returned, 1-5000 (default 200)',
        },
        example: { now: 0, total: 2, counts: { go_around: 2 }, incidents: [{ ts: 0, type: 'go_around', flight: 'UAL12', dst: 'KORD' }] },
        responses: { 502: 'Simulator unreachable' },
    }, async (req, res) => {
        try {
            const qs = new URLSearchParams();
            for (const k of ['since', 'type', 'airport', 'flight', 'limit']) {
                if (req.query[k] != null) qs.set(k, String(req.query[k]));
            }
            const upstream = await simFetch(`http://localhost:8080/data/incidents?${qs}`, { timeout: 10000 });
            if (!upstream.ok) return res.status(upstream.status).json({ error: 'Simulator error' });
            res.json(await upstream.json());
        } catch (e) {
            res.status(502).json({ error: e.message });
        }
    });

    app.get('/api/sim-events', {
        summary: 'Unified simulator event stream and time-series buckets',
        tags: ['simulator'],
        query: {
            since: 'sim-clock epoch seconds',
            type: 'comma-separated event types',
            resolution: 'bucket size in minutes',
            limit: 'maximum events returned',
        },
        responses: { 502: 'Simulator unreachable' },
    }, async (req, res) => {
        try {
            const qs = new URLSearchParams();
            for (const k of ['since', 'type', 'resolution', 'limit']) {
                if (req.query[k] != null) qs.set(k, String(req.query[k]));
            }
            const upstream = await simFetch(`http://localhost:8080/data/events?${qs}`, { timeout: 10000 });
            if (!upstream.ok) return res.status(upstream.status).json({ error: 'Simulator error' });
            res.json(await upstream.json());
        } catch (e) {
            res.status(502).json({ error: e.message });
        }
    });

    // Active ILS approaches (runways in use, feather geometry, intercept fixes)
    app.get('/api/ils', {
        summary: 'Active ILS approaches: runways in use, feather geometry, intercept fixes',
        tags: ['simulator'],
        responses: { 502: 'Simulator unreachable' },
    }, async (req, res) => {
        try {
            const upstream = await simFetch('http://localhost:8080/data/ils', { timeout: 10000 });
            if (!upstream.ok) return res.status(upstream.status).json({ error: 'Simulator error' });
            res.json(await upstream.json());
        } catch (e) {
            res.status(502).json({ error: e.message });
        }
    });

    app.get('/api/flightplans', {
        summary: 'All simulator flight plans (5 s cache)',
        description: 'The full list is large: UI code should pass ?fields=. "now" here is the Node server\'s wall clock.',
        tags: ['simulator'],
        query: { fields: 'comma list of keys to keep per plan (max 20), e.g. hex,phase,atc' },
        example: { now: 0, flightplans: [{ hex: 'a1b2c3', phase: 'cruise' }] },
        responses: { 502: 'Simulator unreachable' },
    }, async (req, res) => {
        try {
            // Normal path: the sim's full list (5 s cache, one upstream call)
            // ?fields=hex,phase,atc trims each plan to those keys (the full list is large)
            const fields = typeof req.query.fields === 'string'
                ? req.query.fields.split(',').map(s => s.trim()).filter(Boolean).slice(0, 20) : null;
            try {
                const all = await cachedAllFlightplans();
                const out = fields
                    ? all.map(fp => Object.fromEntries(fields.filter(k => fp[k] !== undefined).map(k => [k, fp[k]])))
                    : all;
                return res.json({ now: Date.now() / 1000, flightplans: out });
            } catch (e) { /* sim bulk endpoint unavailable: fall back below */ }
            const now = Date.now();
            const cached = [];
            for (const [hex, entry] of _fpCache) {
                if (entry.expiresAt > now && entry.data) cached.push(entry.data);
            }
            res.json({ now: Date.now() / 1000, flightplans: cached });

            // Background: fetch visible airline aircraft not yet in cache (cap 20/req)
            setImmediate(async () => {
                try {
                    const { aircraft = [] } = await cachedAircraftList();
                    const uncached = aircraft.filter(a =>
                        a.squawk !== '1200' && /^[A-Z]{3}\d/.test((a.flight || '').trim()) && !_fpCache.has(a.hex)
                    ).slice(0, 50);
                    for (const ac of uncached) {
                        cachedFlightplan(ac.hex).catch(() => {});
                    }
                } catch {}
            });
        } catch (e) {
            res.status(502).json({ error: e.message });
        }
    });

    // --- Simulator all-aircraft feed ---
    app.get('/api/aircraft', {
        summary: 'All live aircraft from the configured datasource',
        tags: ['aircraft', 'live'],
        example: { now: 0, sim_now: 0, sim_speed: 1, aircraft: [{ hex: 'a1b2c3', flight: 'UAL123', lat: 41.9, lon: -87.9, alt_baro: 35000 }] },
        responses: { 502: 'Simulator unreachable' },
    }, async (req, res) => {
        // Remote sources (adsb.lol, FAA FDPS) have no simulator feed: serve the tracked aircraft.
        if (['adsblol', 'fdps'].includes(liveProvider())) {
            const state = getInMemoryState ? getInMemoryState() : {};
            const aircraft = Object.values(state.aircraftTracking || {});
            return res.json({
                now: Date.now() / 1000,
                aircraft,
            });
        }
        try {
            res.json(await cachedAircraftList());
        } catch (e) {
            res.status(502).json({ error: e.message });
        }
    });

    // --- Simulator single-aircraft lookup (by hex) ---
    app.get('/api/aircraft/:hex', {
        summary: 'One aircraft: live simulator state (or the tracked aircraft with the adsblol and fdps providers), else aircraft-database info',
        description: 'Falls through to GET /api/aircraft/:icao24 (aircraft database) when the live source does not know '
            + 'the hex or the simulator is not running.',
        tags: ['simulator', 'aircraft'],
        params: { hex: 'ICAO hex (or ~ and six hex digits for an FDPS flight without an ICAO address)' },
        fallthrough: true,
    }, async (req, res, next) => {
        if (['adsblol', 'fdps'].includes(liveProvider())) {
            const state = getInMemoryState ? getInMemoryState() : {};
            const tracked = (state.aircraftTracking || {})[req.params.hex.toLowerCase()];
            return tracked ? res.json(tracked) : next();
        }
        try {
            const hex = req.params.hex.toLowerCase();
            const upstream = await simFetch(`http://localhost:8080/data/aircraft/${encodeURIComponent(hex)}`, { timeout: 5000 });
            if (upstream.status === 404) return next();     // not in the sim: try the aircraft database
            if (!upstream.ok) return res.status(upstream.status).json({ error: 'Aircraft not found' });
            res.json(await upstream.json());
        } catch (e) {
            next();                                          // sim not running: aircraft database
        }
    });

    // --- Tile proxy (forwards to tile-proxy-server on port 3004) ---
    app.get('/tile/:layer/:z/:x/:y', {
        summary: 'Map tile, proxied from the tile proxy server on :3004 (cached 1 day)',
        tags: ['tiles'],
        produces: 'image/png',
        responses: { 502: 'Tile proxy unreachable' },
    }, async (req, res) => {
        const { layer, z, x, y } = req.params;
        try {
            const upstream = await simFetch(`http://localhost:3004/tile/${layer}/${z}/${x}/${y}`, { timeout: 10000 });
            if (!upstream.ok) return res.status(upstream.status).end();
            const buf = Buffer.from(await upstream.arrayBuffer());
            const ct = upstream.headers.get('Content-Type') || 'image/png';
            res.set('Content-Type', ct).set('Cache-Control', 'public, max-age=86400').send(buf);
        } catch (e) {
            res.status(502).end();
        }
    });

    // --- Simulator flightplan proxy ---
    app.get('/api/flightplan/hex/:hex', {
        summary: 'One flight plan by hex: from the simulator (cached; 410 with the landing record once it has landed), or from FAA FDPS when dataSource.provider is fdps',
        description: 'With the fdps provider the plan is the FDPS record in simulator shape (dep, dst, route, target_alt, phase = FDPS status in lower case, source: "fdps"); '
            + 'a hex starting with ~ is an FDPS flight without an ICAO address. When a FAA CIFP zip is in tools/ (see lib/nas-navdb.js) the NAS route is expanded into '
            + 'sid_waypoints, waypoints and star_waypoints ({id, lat, lon}), with dep_lat/dep_lon, dst_lat/dst_lon, sid, star, navdata (CIFP cycle) and route_unresolved (items it could not place).',
        tags: ['simulator', 'fdps'],
        params: { hex: 'ICAO hex, or ~ and six hex digits for an FDPS flight without an ICAO address' },
        responses: {
            404: 'No flight plan and no recent landing for that hex',
            410: 'Landed: {error, status: "landed", hex, landing: {flight, dep, dst, rwy, arr_time, duration_s, landed_via, sid, star, ...}}',
            502: 'Simulator unreachable',
            503: 'fdps provider: no flight plan snapshot yet',
        },
    }, async (req, res) => {
        if (liveProvider() === 'fdps') {
            if (!fs.existsSync(fdpsFlightPlanFile)) return res.status(503).json({ error: 'No FDPS flight plans yet' });
            try {
                const record = findFdpsByHex(readFdpsFlightPlans().flights || [], req.params.hex);
                return record ? res.json(fdpsSimFlightPlan(record)) : res.status(404).json({ error: 'Not found' });
            } catch (e) {
                return res.status(503).json({ error: e.message });
            }
        }
        try {
            const data = await cachedFlightplan(req.params.hex.toLowerCase());
            if (!data) return res.status(404).json({ error: 'Not found' });
            if (data.landed) return res.status(410).json(data.body);
            res.json(data);
        } catch (e) {
            res.status(502).json({ error: e.message });
        }
    });
    app.get('/api/flightplan/:reg', {
        summary: 'One flight plan by registration or callsign: from the simulator, or from FAA FDPS when dataSource.provider is fdps',
        tags: ['simulator', 'fdps'],
        params: { reg: 'registration or callsign, e.g. N12345 or UAL123' },
        responses: { 404: 'Not found', 502: 'Simulator unreachable', 503: 'fdps provider: no flight plan snapshot yet' },
    }, async (req, res) => {
        if (liveProvider() === 'fdps') {
            if (!fs.existsSync(fdpsFlightPlanFile)) return res.status(503).json({ error: 'No FDPS flight plans yet' });
            try {
                const record = findFdpsByIdentifier(readFdpsFlightPlans().flights || [], req.params.reg);
                return record ? res.json(fdpsSimFlightPlan(record)) : res.status(404).json({ error: 'Not found' });
            } catch (e) {
                return res.status(503).json({ error: e.message });
            }
        }
        try {
            const upstream = await simFetch(`http://localhost:8080/data/flightplan/reg/${encodeURIComponent(req.params.reg)}`, { timeout: 10000 });
            if (!upstream.ok) return res.status(upstream.status).json({ error: 'Not found' });
            res.json(await upstream.json());
        } catch (e) {
            res.status(502).json({ error: e.message });
        }
    });

    // --- Live data source (the pages' SIMULATED DATA banner) ---
    app.get('/api/data-source', {
        summary: 'The configured live data source, and whether its data is simulated',
        description: 'simulated is true only for the piaware provider reading the local simulator (a localhost URL). '
            + 'public/page-nav.js hides the SIMULATED DATA banner on every page when it is false.',
        tags: ['live'],
        example: { provider: 'fdps', simulated: false },
    }, (req, res) => {
        const dataSource = require('../config-loader').getAll().dataSource || {};
        res.json({ provider: dataSource.provider || 'piaware', simulated: isSimulatedSource(dataSource) });
    });

    // --- PiAware Connectivity Status Endpoint ---
    app.get('/api/piaware-status', async (req, res) => {
        const configLoader = require('../config-loader');
        const config = configLoader.getAll();
        const piAwareUrl = config.dataSource.piAwareUrl;
        const provider = config.dataSource.provider || 'piaware';
        if (provider === 'adsblol' || provider === 'fdps') {
            const state = getInMemoryState ? getInMemoryState() : {};
            return res.json({
                status: 'connected',
                provider,
                aircraft_count: Object.keys(state.aircraftTracking || {}).length,
                url: provider === 'fdps' ? 'FAA SWIM FDPS' : piAwareUrl,
                receiver_lat: state.receiver_lat,
                receiver_lon: state.receiver_lon,
            });
        }
        let originUrl = piAwareUrl;
        try {
            const u = new URL(piAwareUrl);
            originUrl = u.origin;
        } catch (err) {
            // if URL parsing fails, fall back to configured value
            originUrl = piAwareUrl;
        }

        try {
            // Fetch aircraft.json directly to get live aircraft count
            const aircraftJsonUrl = `${originUrl}/data/aircraft.json`;
            let aircraftCount = 0;
            let isConnected = false;
            
            try {
                const aircraftResponse = await fetch(aircraftJsonUrl, { timeout: 3000 });
                if (aircraftResponse.ok) {
                    const data = await aircraftResponse.json();
                    aircraftCount = data?.aircraft?.length || 0;
                    isConnected = true;
                    console.log(`PiAware aircraft.json: ${aircraftCount} aircraft`);
                }
            } catch (e) {
                console.log(`PiAware aircraft.json fetch failed: ${e.message}`);
                // Try root as fallback to check connectivity
                const response = await fetch(originUrl, { timeout: 3000 });
                isConnected = response.ok;
            }

            if (isConnected) {
                const state = getInMemoryState ? getInMemoryState() : {};
                res.json({
                    status: 'connected',
                    aircraft_count: aircraftCount,
                    url: originUrl,
                    receiver_lat: state.receiver_lat,
                    receiver_lon: state.receiver_lon
                });
            } else {
                res.status(response.status).json({
                    status: 'error',
                    message: `PiAware returned HTTP status ${response.status}`,
                    url: originUrl
                });
            }
        } catch (error) {
            console.error('PiAware status check failed:', error);
            let message = 'Failed to connect to PiAware.';
            if (error.name === 'AbortError') {
                message = 'Connection to PiAware timed out.';
            } else if (error.code === 'ECONNREFUSED') {
                message = 'Connection refused by PiAware device.';
            }
            res.status(500).json({
                status: 'unreachable',
                message: message,
                details: error.message,
                url: originUrl
            });
        }
    });

    // --- Health Check ---
    app.get('/api/health', (req, res) => {
        res.json({
            status: 'ok',
            timestamp: new Date().toISOString(),
            positionCacheReady: !!positionCache && positionCache.positions.length > 0,
            serverFilesModified: checkServerFilesModified()
        });
    });

    // --- Server Status: start time and commit info ---
    app.get('/api/server-status', (req, res) => {
        res.json({
            status: 'ok',
            serverStartIso,
            serverUptimeMs: Date.now() - serverStartTs,
            gitCommit: serverGitCommit,
            gitDirty: serverGitDirty,
            timestamp: new Date().toISOString()
        });
    });

    // --- Receiver Location Endpoint ---
    app.get('/api/receiver-location', (req, res) => {
        const state = getInMemoryState();
        res.json({
            lat: state.receiver_lat || 0,
            lon: state.receiver_lon || 0,
            available: typeof state.receiver_lat === 'number' && typeof state.receiver_lon === 'number'
        });
    });

    // --- Cache Status Endpoint ---
    app.get('/api/cache-status', async (req, res) => {
        try {
            const cacheStats = positionCache?.getStats() || {};
            const aircraftDbStats = aircraftDB.getStats();
            const aircraftTypesStats = aircraftTypesDB.getStats();
            
            // Calculate logo coverage statistics
            const airlineDatabase = (opts && opts.airlineDB) ? opts.airlineDB : await getAirlineDatabase(s3, readBucket);
            let airlinesWithLogos = 0;
            let cargoWithLogos = 0;
            let manufacturersWithLogos = 0;
            let totalAirlines = 0;
            let totalCargo = 0;
            let totalManufacturers = 0;
            
            if (airlineDatabase) {
                const manufacturerSet = new Set();
                for (const [code, data] of Object.entries(airlineDatabase)) {
                    if (data && typeof data === 'object' && data.name) {
                        const name = data.name.toLowerCase();
                        const isCargo = name.includes('cargo');
                        
                        if (isCargo) {
                            totalCargo++;
                            if (data.logo) {
                                cargoWithLogos++;
                            }
                        } else {
                            totalAirlines++;
                            if (data.logo) {
                                airlinesWithLogos++;
                            }
                        }
                    }
                    
                    // Check for manufacturer logos (entries that are manufacturer names)
                    if (data && typeof data === 'object' && data.name && !/^[A-Z]{3}$/.test(code)) {
                        manufacturerSet.add(data.name);
                        if (data.logo) {
                            manufacturersWithLogos++;
                        }
                    }
                }
                totalManufacturers = manufacturerSet.size;
            }
            
            // Count actual logos stored in S3
            let s3LogoCount = 0;
            try {
                const logoFiles = await listS3Files(s3, readBucket, 'logos/', 1000);
                s3LogoCount = logoFiles.length;
            } catch (error) {
                console.warn('Failed to count logos in S3:', error.message);
            }
            
            const stats = {
                positionCache: {
                    totalPositions: cacheStats.totalPositions || 0,
                    uniqueAircraft: cacheStats.uniqueAircraft || 0,
                    uniqueFlights: cacheStats.uniqueFlights || 0,
                    uniqueAirlines: cacheStats.uniqueAirlines || 0,
                    lastRefresh: cacheStats.lastRefresh || 'Never',
                    cacheMemoryMb: cacheStats.cacheMemoryMb || 0
                },
                aircraftDatabase: {
                    loaded: aircraftDbStats.loaded,
                    aircraftCount: aircraftDbStats.aircraftCount,
                    source: aircraftDbStats.source,
                    downloaded: aircraftDbStats.downloaded
                },
                typeDatabase: {
                    loaded: aircraftTypesStats.loaded,
                    typeCount: aircraftTypesStats.typeCount,
                    created: aircraftTypesStats.created,
                    version: aircraftTypesStats.version
                },
                apiCache: {
                    historicalStats: Object.keys(cache.historicalStats || {}).length,
                    squawkTransitions: Object.keys(cache.squawkTransitions || {}).length,
                    airlineStats: Object.keys(cache.airlineStats || {}).length
                },
                logoCache: {
                    cachedLogos: Object.keys(cache.logoCache || {}).length,
                    totalRequests: cache.logoRequests || 0,
                    cacheHits: cache.logoCacheHits || 0,
                    cacheMisses: cache.logoCacheMisses || 0
                },
                logoCoverage: {
                    airlinesWithLogos: airlinesWithLogos,
                    totalAirlines: totalAirlines,
                    cargoWithLogos: cargoWithLogos,
                    totalCargo: totalCargo,
                    manufacturersWithLogos: manufacturersWithLogos,
                    totalManufacturers: totalManufacturers,
                    logosInS3: s3LogoCount
                },
                s3Operations: {
                    reads: cache.s3Reads || 0,
                    writes: cache.s3Writes || 0,
                    errors: cache.s3Errors || 0,
                    lastRead: cache.lastRead ? new Date(cache.lastRead).toISOString() : 'Never',
                    lastWrite: cache.lastWrite ? new Date(cache.lastWrite).toISOString() : 'Never'
                },
                lastProcessing: {
                    flights: cache.lastFlightsProcessing ? new Date(cache.lastFlightsProcessing).toISOString() : 'Never',
                    airlines: cache.lastAirlinesProcessing ? new Date(cache.lastAirlinesProcessing).toISOString() : 'Never',
                    squawks: cache.lastSquawksProcessing ? new Date(cache.lastSquawksProcessing).toISOString() : 'Never',
                    heatmap: cache.lastHeatmapProcessing ? new Date(cache.lastHeatmapProcessing).toISOString() : 'Never',
                    positions: cache.lastPositionsProcessing ? new Date(cache.lastPositionsProcessing).toISOString() : 'Never',
                    hourlyRollup: cache.lastHourlyRollup ? new Date(cache.lastHourlyRollup).toISOString() : 'Never'
                }
            };
            res.json(stats);
        } catch (error) {
            console.error('Error getting cache status:', error);
            res.status(500).json({ error: 'Failed to get cache status' });
        }
    });

    // --- Airline Database Endpoint ---
    app.get('/api/airline-database', async (req, res) => {
        try {
            const airlineDatabase = (opts && opts.airlineDB) ? opts.airlineDB : await getAirlineDatabase(s3, readBucket);
            // Airline DB is a fairly large JSON object; allow the client to cache it for a short time
            // to avoid repeated downloads and browser conditional requests. We keep the TTL at 1 hour.
            res.setHeader('Cache-Control', 'public, max-age=3600');
            res.json(airlineDatabase || {});
        } catch (error) {
            console.error('Error getting airline database:', error);
            res.status(500).json({ error: 'Failed to get airline database' });
        }
    });

    // --- UI Config Endpoint ---
    app.get('/api/config', (req, res) => {
        try {
            const config = require('../config-loader');
            console.log('Config loaded, accessing UI properties...');
            const isSimulator = isSimulatedSource(config.getAll().dataSource);
            const result = {
                defaultTimeRanges: config.get('ui', 'defaultTimeRanges'),
                quickTimeButtons: config.get('ui', 'quickTimeButtons'),
                graph: config.get('ui', 'graph'),
                reception: config.get('ui', 'reception'),
                heatmap: {
                    ...config.get('ui', 'heatmap'),
                    mapCenter: config.mapCenter
                },
                table: config.get('ui', 'table'),
                isSimulator,
            };
            console.log('Config result:', JSON.stringify(result, null, 2));
            res.json(result);
        } catch (error) {
            console.error('Error loading config:', error);
            res.status(500).json({ error: 'Failed to load config' });
        }
    });

    // --- Aircraft Lookup Endpoint (ICAO24 to Registration) ---
    app.get('/api/aircraft/:icao24', {
        summary: 'Aircraft-database info (registration, model, manufacturer) for an ICAO24 hex',
        description: 'Reached through GET /api/aircraft/:hex when the simulator does not have that aircraft.',
        tags: ['aircraft'],
        params: { icao24: 'ICAO hex' },
        responses: { 404: 'Aircraft not found' },
    }, (req, res) => {
        try {
            const icao24 = req.params.icao24;
            const aircraft = aircraftDB.lookup(icao24);
            
            if (!aircraft) {
                return res.status(404).json({ 
                    error: 'Aircraft not found',
                    icao24: icao24
                });
            }
            
            res.json({
                icao24: icao24.toLowerCase(),
                ...aircraft
            });
        } catch (error) {
            console.error('Error looking up aircraft:', error);
            res.status(500).json({ error: 'Failed to lookup aircraft' });
        }
    });

    // --- Aircraft Database Status ---
    app.get('/api/aircraft-database/status', (req, res) => {
        try {
            const stats = aircraftDB.getStats();
            res.json(stats);
        } catch (error) {
            console.error('Error getting aircraft database status:', error);
            res.status(500).json({ error: 'Failed to get database status' });
        }
    });

    // --- Batch Aircraft Lookup ---
    app.post('/api/aircraft/batch', (req, res) => {
        try {
            const icao24List = req.body.icao24 || [];
            
            if (!Array.isArray(icao24List)) {
                return res.status(400).json({ error: 'Request body must contain an array of icao24 codes' });
            }
            
            const results = {};
            for (const icao24 of icao24List) {
                const aircraft = aircraftDB.lookup(icao24);
                if (aircraft) {
                    results[icao24.toLowerCase()] = aircraft;
                }
            }
            
            res.json({
                requested: icao24List.length,
                found: Object.keys(results).length,
                results: results
            });
        } catch (error) {
            console.error('Error in batch aircraft lookup:', error);
            res.status(500).json({ error: 'Failed to lookup aircraft' });
        }
    });

        // --- Batch Flights Lookup (lightweight) ---
        // Accepts { icao24: ['a1b2c3', ...] } and returns { results: { '<icao>': { ... } } }
        // This endpoint is intentionally lightweight: it prefers in-memory active flights,
        // then falls back to aircraft DB entries. It avoids expensive S3 scans to keep
        // responses fast for frontend batch enrichment.
        app.post('/api/flights/batch', (req, res) => {
            try {
                const icao24List = req.body && req.body.icao24 ? req.body.icao24 : [];
                if (!Array.isArray(icao24List)) {
                    return res.status(400).json({ error: 'Request body must contain an array of icao24 codes' });
                }

                const results = {};
                const state = getInMemoryState ? getInMemoryState() : {};
                const activeFlights = state.activeFlights || {};

                for (const raw of icao24List) {
                    if (!raw) continue;
                    const lk = raw.toString().toLowerCase();

                    // Prefer an active flight if available
                    if (activeFlights && activeFlights[lk]) {
                        results[lk] = activeFlights[lk];
                        continue;
                    }

                    // Fallback to aircraft DB lookup (registration/type info)
                    try {
                        const aircraft = aircraftDB.lookup(raw);
                        if (aircraft) {
                            results[lk] = aircraft;
                            continue;
                        }
                    } catch (err) {
                        // ignore individual lookup errors
                    }
                }

                res.json({ requested: icao24List.length, found: Object.keys(results).length, results });
            } catch (error) {
                console.error('Error in batch flights lookup:', error);
                res.status(500).json({ error: 'Failed to lookup flights' });
            }
        });

    // --- Logo Serving Endpoint ---
    app.get('/api/v1logos/:airlineCode', async (req, res) => {
        try {
            // Initialize logo cache stats if not exists
            if (!cache.logoRequests) cache.logoRequests = 0;
            if (!cache.logoCacheHits) cache.logoCacheHits = 0;
            if (!cache.logoCacheMisses) cache.logoCacheMisses = 0;
            
            cache.logoRequests++;
            
            const airlineCode = req.params.airlineCode.toUpperCase();
            let logoKey = `logos/${airlineCode}.png`;

            // Check if logo is cached in memory
            if (!cache.logoCache) {
                cache.logoCache = {};
            }

            // Clear cache for CESSNA (temporary fix)
            if (airlineCode === 'CESSNA') {
                delete cache.logoCache[airlineCode];
            }

            if (cache.logoCache[airlineCode]) {
                // Serve from cache - handle both old and new cache formats
                cache.logoCacheHits++;
                const cached = cache.logoCache[airlineCode];
                if (cached.buffer && cached.contentType) {
                    // New format
                    res.setHeader('Content-Type', cached.contentType);
                    res.setHeader('Cache-Control', 'public, max-age=3600'); // Cache for 1 hour
                    res.setHeader('X-Cache', 'HIT'); // Indicate cache hit
                    res.send(cached.buffer);
                } else {
                    // Old format (buffer only)
                    res.setHeader('Content-Type', 'image/png');
                    res.setHeader('Cache-Control', 'public, max-age=3600'); // Cache for 1 hour
                    res.setHeader('X-Cache', 'HIT'); // Indicate cache hit
                    res.send(cached);
                }
                return;
            }

            // Cache miss - increment counter
            cache.logoCacheMisses++;

            // Try PNG first, then SVG
            let data;
            let contentType = 'image/png';
            try {
                const params = {
                    Bucket: readBucket,
                    Key: logoKey
                };
                data = await s3.send(new GetObjectCommand(params));
            } catch (pngError) {
                // Try SVG
                logoKey = `logos/${airlineCode}.svg`;
                contentType = 'image/svg+xml';
                const params = {
                    Bucket: readBucket,
                    Key: logoKey
                };
                data = await s3.send(new GetObjectCommand(params));
            }

            // Read the entire logo into memory as buffer
            const chunks = [];
            for await (const chunk of data.Body) {
                chunks.push(chunk);
            }
            const logoBuffer = Buffer.concat(chunks);

            // Cache the logo buffer with content type
            cache.logoCache[airlineCode] = { buffer: logoBuffer, contentType };

            // Set appropriate headers
            res.setHeader('Content-Type', contentType);
            res.setHeader('Cache-Control', 'public, max-age=3600'); // Cache for 1 hour
            res.setHeader('X-Cache', 'MISS'); // Indicate cache miss

            // Send the logo data
            res.send(logoBuffer);

        } catch (error) {
            // If logo not found, return a default response
            res.status(404).json({ error: 'Logo not found' });
        }
    });

    // --- Logo Serving Endpoint v2 ---
    app.get('/api/v2logos/:airlineCode', async (req, res) => {
        try {
            // Initialize logo cache stats if not exists
            if (!cache.logoRequests) cache.logoRequests = 0;
            if (!cache.logoCacheHits) cache.logoCacheHits = 0;
            if (!cache.logoCacheMisses) cache.logoCacheMisses = 0;
            
            cache.logoRequests++;
            
            const airlineCode = req.params.airlineCode.toUpperCase();
            let logoKey = `logos/${airlineCode}.png`;

            // Check if logo is cached in memory
            if (!cache.logoCache) {
                cache.logoCache = {};
            }

            // Clear cache for CESSNA (temporary fix)
            if (airlineCode === 'CESSNA') {
                delete cache.logoCache[airlineCode];
            }

            // Negative cache: null means confirmed missing — skip S3 entirely
            if (cache.logoCache[airlineCode] === null) {
                return res.status(404).json({ error: 'Logo not found' });
            }

            if (cache.logoCache[airlineCode]) {
                // Serve from cache - handle both old and new cache formats
                cache.logoCacheHits++;
                const cached = cache.logoCache[airlineCode];
                if (cached.buffer && cached.contentType) {
                    res.setHeader('Content-Type', cached.contentType);
                    res.setHeader('Cache-Control', 'public, max-age=3600');
                    res.setHeader('X-Cache', 'HIT');
                    res.send(cached.buffer);
                } else {
                    res.setHeader('Content-Type', 'image/png');
                    res.setHeader('Cache-Control', 'public, max-age=3600');
                    res.setHeader('X-Cache', 'HIT');
                    res.send(cached);
                }
                return;
            }

            // Cache miss - increment counter
            cache.logoCacheMisses++;

            // Try PNG first, then SVG
            let data;
            let contentType = 'image/png';
            try {
                data = await s3.send(new GetObjectCommand({ Bucket: readBucket, Key: logoKey }));
            } catch (pngError) {
                try {
                    logoKey = `logos/${airlineCode}.svg`;
                    contentType = 'image/svg+xml';
                    data = await s3.send(new GetObjectCommand({ Bucket: readBucket, Key: logoKey }));
                } catch (svgError) {
                    // Both failed — store negative cache entry so future requests are instant
                    cache.logoCache[airlineCode] = null;
                    return res.status(404).json({ error: 'Logo not found' });
                }
            }

            // Read the entire logo into memory as buffer
            const chunks = [];
            for await (const chunk of data.Body) {
                chunks.push(chunk);
            }
            const logoBuffer = Buffer.concat(chunks);

            // Cache the logo buffer with content type
            cache.logoCache[airlineCode] = { buffer: logoBuffer, contentType };

            res.setHeader('Content-Type', contentType);
            res.setHeader('Cache-Control', 'public, max-age=86400');
            res.setHeader('X-Cache', 'MISS');
            res.send(logoBuffer);

        } catch (error) {
            res.status(404).json({ error: 'Logo not found' });
        }
    });

    // --- Aircraft Types Endpoint ---
    app.get('/api/aircraft-types', async (req, res) => {
        try {
            const fs = require('fs').promises;
            const data = await fs.readFile('aircraft_types.json', 'utf8');
            const aircraftTypes = JSON.parse(data);
            res.json(aircraftTypes);
        } catch (error) {
            console.error('Error loading aircraft types:', error);
            res.status(500).json({ error: 'Failed to load aircraft types' });
        }
    });

    // --- Airlines Endpoint ---
    app.get('/api/airlines', async (req, res) => {
        try {
            // Prefer the S3-backed airline database (keeps logos up-to-date).
            const airlineDatabase = (opts && opts.airlineDB) ? opts.airlineDB : await getAirlineDatabase(s3, readBucket);
            // Return the airline database object (fallback to empty object handled in getAirlineDatabase)
            // Allow the browser to cache for a short time; avoid unnecessary repeated downloads
            res.setHeader('Cache-Control', 'public, max-age=3600');
            return res.json(airlineDatabase);
        } catch (error) {
            console.error('Error loading airlines:', error);
            res.status(500).json({ error: 'Failed to load airlines' });
        }
    });

    // --- Heatmap Endpoint (uses cached in-memory data) ---
    app.get('/api/heatmap', async (req, res) => {
        try {
            const { airline, type, manufacturer, window } = req.query;
            
            // Load positions into memory if not already loaded (happens once at startup via background task)
            if (!allHeatmapPositions) {
                console.log('[heatmap] Positions not yet loaded in memory, loading now...');
                
                // Try to load from write bucket first (most recent data)
                try {
                    const minuteFiles = await listS3Files(s3, writeBucket, 'data/piaware_aircraft_log');
                    if (minuteFiles && minuteFiles.length > 0) {
                        console.log(`[heatmap] Found ${minuteFiles.length} minute files in write bucket`);
                        allHeatmapPositions = await loadHeatmapPositionsFromFiles(s3, writeBucket, minuteFiles);
                    }
                } catch (writeErr) {
                    console.log('[heatmap] Write bucket load failed, trying read bucket...');
                    const minuteFiles = await listS3Files(s3, readBucket, 'data/piaware_aircraft_log');
                    allHeatmapPositions = await loadHeatmapPositionsFromFiles(s3, readBucket, minuteFiles);
                }
                
                heatmapPositionsLastLoaded = Date.now();
                console.log(`[heatmap] Loaded ${allHeatmapPositions.length} positions into memory cache`);
            }
            
            if (!allHeatmapPositions || allHeatmapPositions.length === 0) {
                console.log('[heatmap] No positions available');
                return res.json([]);
            }
            
            // Use cached positions - no need to re-scan S3
            const combinedPositions = [...allHeatmapPositions];
            
            // Determine time window - use NOW as reference (not max timestamp in data)
            let cutoffTime = null;
            if (window && window !== 'all') {
                const now = Date.now();
                
                if (window === '1h') {
                    cutoffTime = new Date(now - 1 * 60 * 60 * 1000);
                } else if (window === '4h') {
                    cutoffTime = new Date(now - 4 * 60 * 60 * 1000);
                } else if (window === '6h') {
                    cutoffTime = new Date(now - 6 * 60 * 60 * 1000);
                } else if (window === '12h') {
                    cutoffTime = new Date(now - 12 * 60 * 60 * 1000);
                } else if (window === '24h') {
                    cutoffTime = new Date(now - 24 * 60 * 60 * 1000);
                } else if (window === '7d') {
                    cutoffTime = new Date(now - 7 * 24 * 60 * 60 * 1000);
                }
            }
            
            // Filter and aggregate positions
            const grid = {};
            const gridSize = 1.852 / 111; // ~1 nautical mile
            let filtered = 0;
            let windowFiltered = 0;
            
            for (const pos of combinedPositions) {
                // Apply time filter
                if (cutoffTime && pos.timestamp) {
                    let recordTime;
                    if (typeof pos.timestamp === 'string') {
                        recordTime = new Date(pos.timestamp);
                    } else if (typeof pos.timestamp === 'number') {
                        recordTime = new Date(pos.timestamp * 1000);
                    } else if (pos.timestamp instanceof Date) {
                        recordTime = pos.timestamp;
                    }
                    if (recordTime && recordTime < cutoffTime) {
                        windowFiltered++;
                        continue;
                    }
                }
                
                // Apply airline filter
                if (airline) {
                    const callsign = (pos.Flight || '').trim().toUpperCase();
                    if (callsign.length < 3 || !callsign.startsWith(airline.toUpperCase())) {
                        continue;
                    }
                }
                
                // Apply type filter
                if (type && (!pos.Aircraft_type || pos.Aircraft_type !== type)) {
                    continue;
                }
                
                // Apply manufacturer filter
                if (manufacturer && (!pos.manufacturer || pos.manufacturer !== manufacturer)) {
                    continue;
                }
                
                // Aggregate into grid cell
                const latIdx = Math.floor(pos.lat / gridSize);
                const lonIdx = Math.floor(pos.lon / gridSize);
                const key = `${latIdx},${lonIdx}`;
                
                if (!grid[key]) {
                    grid[key] = {
                        lat_min: latIdx * gridSize,
                        lat_max: (latIdx + 1) * gridSize,
                        lon_min: lonIdx * gridSize,
                        lon_max: (lonIdx + 1) * gridSize,
                        count: 0
                    };
                }
                grid[key].count++;
                filtered++;
            }
            
            const gridData = Object.values(grid);
            console.log(`[heatmap] Window=${window} cutoff=${cutoffTime ? cutoffTime.toISOString() : 'none'} → Filtered ${filtered}/${combinedPositions.length} (${windowFiltered} outside window) → ${gridData.length} cells (mfg=${manufacturer}, type=${type}, airline=${airline})`);
            
            res.json(gridData);
            
        } catch (error) {
            console.error('Error in heatmap endpoint:', error);
            res.status(500).json({ error: 'Failed to generate heatmap data', details: error.message });
        }
    });
    
    // Helper function to load positions from S3 files into memory
    async function loadHeatmapPositionsFromFiles(s3, bucket, minuteFiles) {
        if (!minuteFiles || minuteFiles.length === 0) {
            console.log('[heatmap] No minute files provided');
            return [];
        }
        
        const allPositions = [];
        const sortedFiles = minuteFiles.sort((a, b) => b.Key.localeCompare(a.Key));
        const filesToLoad = sortedFiles.slice(0, Math.min(sortedFiles.length, 10000));
        
        console.log(`[heatmap] Loading ${filesToLoad.length} files into memory with enrichment...`);
        
        // Load aircraft cache for enrichment
        const cache = await loadAircraftCache();
        
        let loadedCount = 0;
        let enrichedCount = 0;
        
        for (const file of filesToLoad) {
            try {
                const data = await downloadAndParseS3File(s3, bucket, file.Key);
                if (data) {
                    const positions = Array.isArray(data) ? data : [data];
                    const validPositions = positions.filter(pos => {
                        if (!pos) return false;
                        const lat = pos.lat || pos.Latitude || pos.latitude;
                        const lon = pos.lon || pos.Longitude || pos.longitude;
                        return lat && lon && typeof lat === 'number' && typeof lon === 'number';
                    }).map(pos => {
                        // Normalize position data
                        const icao = pos.ICAO || pos.hex || pos.icao;
                        let aircraftType = pos.Aircraft_type || pos.type || pos.aircraft_type;
                        
                        // Enrich with aircraft database (get typecode)
                        if (icao && cache.aircraft && cache.aircraft[icao] && cache.aircraft[icao].typecode) {
                            aircraftType = cache.aircraft[icao].typecode;
                            enrichedCount++;
                        }
                        
                        // Enrich with type info (manufacturer, body type)
                        let manufacturer = pos.manufacturer;
                        let bodyType = pos.bodyType;
                        if (aircraftType && aircraftType !== 'N/A') {
                            const typeInfo = aircraftTypesDB.lookup(aircraftType);
                            if (typeInfo) {
                                manufacturer = typeInfo.manufacturer;
                                bodyType = typeInfo.bodyType;
                            }
                        }
                        
                        return {
                            lat: pos.lat || pos.Latitude || pos.latitude,
                            lon: pos.lon || pos.Longitude || pos.longitude,
                            timestamp: pos.timestamp || pos.Timestamp || pos.First_Seen || pos.Last_Seen || file.LastModified,
                            Aircraft_type: aircraftType,
                            Flight: pos.Flight || pos.flight || pos.callsign,
                            manufacturer: manufacturer,
                            bodyType: bodyType,
                            ICAO: icao,
                            Registration: pos.Registration || pos.registration
                        };
                    });
                    
                    allPositions.push(...validPositions);
                    loadedCount++;
                }
            } catch (err) {
                console.warn(`[heatmap] Error loading ${file.Key}: ${err.message}`);
            }
        }
        
        console.log(`[heatmap] Loaded ${allPositions.length} positions from ${loadedCount} files (enriched ${enrichedCount} with aircraft DB)`);
        return allPositions;
    }

    // Endpoint to clear heatmap cache
    app.get('/api/heatmap-cache-clear', (req, res) => {
        clearHeatmapCache();
        res.json({ message: 'Heatmap cache cleared' });
    });

    // Debug endpoint to check heatmap data loading stats
    app.get('/api/heatmap-stats', async (req, res) => {
        try {
            const allPositions = await loadAllHeatmapPositions(s3, readBucket);
            
            // Count positions with and without aircraft type
            let withType = 0, withoutType = 0, withManufacturer = 0;
            const manufacturerCounts = {};
            const typeCounts = {};
            let minTimestamp = Infinity, maxTimestamp = -Infinity;
            
            for (const pos of allPositions) {
                if (pos.Aircraft_type && pos.Aircraft_type !== 'N/A') {
                    withType++;
                    typeCounts[pos.Aircraft_type] = (typeCounts[pos.Aircraft_type] || 0) + 1;
                } else {
                    withoutType++;
                }
                
                if (pos.manufacturer) {
                    withManufacturer++;
                    manufacturerCounts[pos.manufacturer] = (manufacturerCounts[pos.manufacturer] || 0) + 1;
                }
                
                // Track timestamp range
                if (pos.timestamp) {
                    let ts;
                    if (typeof pos.timestamp === 'number') {
                        ts = pos.timestamp < 10000000000 ? pos.timestamp * 1000 : pos.timestamp;
                    } else if (typeof pos.timestamp === 'string') {
                        ts = new Date(pos.timestamp).getTime();
                    }
                    if (ts && !isNaN(ts)) {
                        minTimestamp = Math.min(minTimestamp, ts);
                        maxTimestamp = Math.max(maxTimestamp, ts);
                    }
                }
            }
            
            // Get top manufacturers
            const topManufacturers = Object.entries(manufacturerCounts)
                .sort((a, b) => b[1] - a[1])
                .slice(0, 10);
            
            // Get top types
            const topTypes = Object.entries(typeCounts)
                .sort((a, b) => b[1] - a[1])
                .slice(0, 10);
            
            // Calculate date range
            let dateRangeInfo = {
                hasTimestamps: minTimestamp !== Infinity && maxTimestamp !== -Infinity
            };
            if (dateRangeInfo.hasTimestamps) {
                dateRangeInfo.minDate = new Date(minTimestamp).toISOString();
                dateRangeInfo.maxDate = new Date(maxTimestamp).toISOString();
                dateRangeInfo.spanDays = Math.round((maxTimestamp - minTimestamp) / (1000 * 60 * 60 * 24));
                dateRangeInfo.spanHours = Math.round((maxTimestamp - minTimestamp) / (1000 * 60 * 60));
            }
            
            res.json({
                totalPositions: allPositions.length,
                positionsWithType: withType,
                positionsWithoutType: withoutType,
                positionsWithManufacturer: withManufacturer,
                topManufacturers: Object.fromEntries(topManufacturers),
                topTypes: Object.fromEntries(topTypes),
                dateRange: dateRangeInfo
            });
        } catch (error) {
            console.error('Error in heatmap-stats endpoint:', error);
            res.status(500).json({ error: 'Failed to get heatmap stats', details: error.message });
        }
    });

    // --- Positions Endpoint ---
    app.get('/api/positions', async (req, res) => {
        try {
            // ?live=1: only aircraft seen in the last `recentSec` seconds (default 120),
            // with their newest `trail` points (default 3). A few hundred KB instead of
            // a whole time window, which took seconds to serialize and stalled the server.
            if (req.query.live && positionCache?.getRecentTrails) {
                const recentSec = Math.min(Math.max(parseInt(req.query.recentSec || '120', 10) || 120, 1), 3600);
                const trail = Math.min(Math.max(parseInt(req.query.trail || '3', 10) || 3, 1), 50);
                const positions = positionCache.getRecentTrails(recentSec * 1000, trail);
                const aircraftCount = new Set(positions.map(p => p.hex)).size;
                return res.json({ aircraftCount, positions });
            }
            const hours = parseInt(req.query.hours || '24', 10);
            // Try to get positions from cache first, fall back to enriched historical positions
            let positions = positionCache?.getPositionsByTimeWindow(hours);
            if (!positions || positions.length === 0) {
                // Fall back to enriched historical positions from heatmap loading
                positions = (await loadAllHeatmapPositions(s3, readBucket)) || [];
            }
            const aircraftCount = new Set(positions.map(p => p.hex)).size;
            res.json({
                aircraftCount,
                positions
            });
        } catch (error) {
            console.error('Error in positions endpoint:', error);
            res.status(500).json({ error: 'Failed to get positions' });
        }
    });

    // --- Squawk Lookup Endpoint ---
    // Returns the most-recent squawk value known for a given hex (icao24)
    app.get('/api/squawk', async (req, res) => {
        try {
            const hexRaw = (req.query.hex || '').toString().trim();
            if (!hexRaw) return res.status(400).json({ error: 'Missing hex parameter' });
            const hex = hexRaw.toLowerCase();

            // Attempt to find recent positions for this hex and return the newest squawk
            const positions = positionCache?.getAircraftPositions(hex) || [];
            let squawk = null;
            if (Array.isArray(positions) && positions.length > 0) {
                // Stored order mixes newest-first (startup load) and oldest-first (live appends).
                let newestTs = -Infinity;
                for (const p of positions) {
                    const v = p && (p.squawk || p.sqk);
                    if (v && (p.timestamp || 0) >= newestTs) {
                        newestTs = p.timestamp || 0;
                        squawk = v;
                    }
                }
            }

            // If no squawk found in live data, check historical data
            if (!squawk && allHeatmapPositions) {
                const historicalPositions = allHeatmapPositions.filter(p => p.hex === hex && (p.squawk || p.sqk));
                if (historicalPositions.length > 0) {
                    // Sort by timestamp descending to get the most recent
                    historicalPositions.sort((a, b) => (b.timestamp || 0) - (a.timestamp || 0));
                    squawk = historicalPositions[0].squawk || historicalPositions[0].sqk || null;
                }
            }

            return res.json({ squawk });
        } catch (err) {
            console.error('[squawk-api] Error:', err);
            res.status(500).json({ error: 'Failed to lookup squawk' });
        }
    });

    // --- Lightweight Flight Lookup (single aircraft) ---
    // Returns a small `flight` object for a given icao/hex to support client-side polling
    app.get('/api/flight', async (req, res) => {
        try {
            const icaoRaw = (req.query.icao || req.query.hex || '').toString().trim();
            if (!icaoRaw) return res.status(400).json({ error: 'Missing icao/hex parameter' });
            const icao = icaoRaw.toLowerCase();

            // Pull recent positions for this aircraft
            const positions = positionCache?.getAircraftPositions(icao) || [];
            if (!positions || positions.length === 0) return res.status(404).json({ error: 'No data' });

            // Use the most recent position as the source of basic flight metadata
            const recent = positions[positions.length - 1]; // cache lists are oldest-first
            const flight = {
                icao: recent.hex,
                flight: recent.callsign || recent.flight || '',
                callsign: recent.callsign || recent.flight || '',
                registration: recent.registration || recent.Reg || '',
                squawk: recent.squawk || recent.sqk || null,
                sqk: recent.squawk || recent.sqk || null,
                lat: recent.lat,
                lon: recent.lon,
                alt: recent.alt,
                gs: recent.gs,
                track: recent.track || recent.heading || null,
                timestamp: recent.timestamp
            };

            return res.json({ flight });
        } catch (err) {
            console.error('[flight-api] Error:', err);
            res.status(500).json({ error: 'Failed to fetch flight' });
        }
    });

    // --- Track endpoint ---
    // Returns recent track points for an aircraft hex over the requested minutes window
    app.get('/api/track', async (req, res) => {
        try {
            const hexRaw = (req.query.hex || req.query.icao || '').toString().trim();
            if (!hexRaw) return res.status(400).json({ error: 'Missing hex parameter' });
            const hex = hexRaw.toLowerCase();
            const minutes = Math.max(1, parseInt(req.query.minutes || '10', 10));

            // Retrieve positions for this aircraft from the in-memory cache
            const positions = positionCache?.getAircraftPositions(hex) || [];
            if (!positions || positions.length === 0) return res.status(404).json({ track: [] });

            const cutoff = Date.now() - (minutes * 60 * 1000);
            // Filter positions by cutoff (if timestamp present) and normalize fields
            const pts = positions
                .filter(p => !p.timestamp || p.timestamp >= cutoff)
                .map(p => ({ lat: p.lat, lon: p.lon, alt: (p.alt || p.altitude || null), timestamp: p.timestamp }))
                .sort((a, b) => (a.timestamp || 0) - (b.timestamp || 0));

            // Calculate vertical rates for each point (feet per minute)
            for (let i = 0; i < pts.length; i++) {
                if (i === 0) {
                    pts[i].vertical_rate = 0; // No previous point to calculate from
                } else {
                    const prev = pts[i - 1];
                    const curr = pts[i];
                    const timeDiffSeconds = (curr.timestamp - prev.timestamp) / 1000;
                    const altDiffFeet = (curr.alt || 0) - (prev.alt || 0);

                    if (timeDiffSeconds > 0 && timeDiffSeconds < 300) { // Valid time diff (max 5 minutes)
                        pts[i].vertical_rate = (altDiffFeet / timeDiffSeconds) * 60; // Convert to feet per minute
                    } else {
                        pts[i].vertical_rate = 0;
                    }
                }
            }

            return res.json({ track: pts });
        } catch (err) {
            console.error('[track-api] Error:', err);
            res.status(500).json({ error: 'Failed to fetch track' });
        }
    });
}


module.exports = { setupApiRoutes, _fpCacheForTest: _fpCache };
