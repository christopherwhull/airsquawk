const fs = require('fs');
const path = require('path');
const http = require('http');
const { spawn } = require('child_process');
const express = require('express');
const socketIo = require('socket.io');
const axios = require('axios');
const morgan = require('morgan');
const { S3Client, PutObjectCommand, HeadBucketCommand, CreateBucketCommand, HeadObjectCommand } = require('@aws-sdk/client-s3');

const config = require('./config-loader');
const { getAirlineDatabase, getAircraftTypesDatabase } = require('./lib/databases');
const { registration_from_hexid } = require('./lib/registration');
const { setupApiRoutes } = require('./lib/api-routes');
const { setupApiV2 } = require('./lib/api-v2');
let apiV2 = null; // set in initialize(); fetchDataOnce publishes each tick to it
const { computeAirlineStatsData, computeSquawkTransitionsData, computeHistoricalStatsData, remakeHourlyRollup } = require('./lib/aggregators');
const logger = require('./lib/logger');
const { listS3Files, downloadAndParseS3File } = require('./lib/s3-helpers');
const PositionCache = require('./lib/position-cache');
const aircraftDB = require('./lib/aircraft-database');
const aircraftTypesDB = require('./lib/aircraft-types-db');
const S3JobRunner = require('./lib/s3-job-runner');
const { createFdpsLiveSource } = require('./lib/fdps-live');
const { defaultNavDb, describeNavDb, CIFP_PAGE } = require('./lib/nas-navdb');

const app = express();
// Record every route (and its inline description) for GET /api and /api/openapi.json
require('./lib/route-docs').installRouteDocs(app);
const server = http.createServer(app);
const io = socketIo(server);

// NOTE: Restart workflow details — This server supports a secure /api/restart endpoint
// which can be triggered by CI or other automation using a token set in the RESTART_API_TOKEN
// environment variable. Restart scripts are located in /tools/. If you update node code,
// call the endpoint (or run `npm run restart:node`/`npm run restart:auto`) to apply changes.

// --- Load Configuration ---
const PORT = config.server.mainPort;
const PIAWARE_URL = config.dataSource.piAwareUrl;
const DATA_SOURCE_PROVIDER = config.dataSource.provider || 'piaware';
const ADSBLOL_API_KEY_ENV = config.dataSource.apiKeyEnv || 'ADSBLOL_API_KEY';
const ADSBLOL_API_KEY = process.env[ADSBLOL_API_KEY_ENV] || config.dataSource.apiKey || null;
// FAA FDPS as the live source: aircraft from the relay's flight plan snapshot, within
// fdpsRadiusNm of the receiver position (0 for anywhere), reported in the last fdpsMaxAgeSeconds.
const FDPS_LIVE = DATA_SOURCE_PROVIDER === 'fdps' ? createFdpsLiveSource({
    file: path.join(__dirname, 'runtime', 'fdps-flightplans.json'),
    lat: Number(config.dataSource.receiverLat || 0),
    lon: Number(config.dataSource.receiverLon || 0),
    radiusNm: Number(config.dataSource.fdpsRadiusNm ?? 250),
    maxAgeSec: Number(config.dataSource.fdpsMaxAgeSeconds ?? 60),
    // CIFP airports give the distance to the destination for the calculated flight phase
    navdb: { get: () => defaultNavDb().get() },
}) : null;
// Providers whose positions do not come from a local receiver, so receiver.json and
// reception (range/bearing) records do not apply.
const REMOTE_PROVIDER = DATA_SOURCE_PROVIDER === 'adsblol' || DATA_SOURCE_PROVIDER === 'fdps';
const BUCKET_NAME = config.buckets.readBucket;
const WRITE_BUCKET_NAME = config.buckets.writeBucket;
const STATE_FILE = path.join(__dirname, config.state.stateFile);

const s3 = new S3Client({
    endpoint: config.s3.endpoint,
    region: config.s3.region,
    credentials: config.s3.credentials,
    forcePathStyle: config.s3.forcePathStyle,
});

// Ensure runtime directory exists for logs/state
try {
    const accessLogPath = path.join(__dirname, config.server.accessLogFile);
    const stateFilePath = path.join(__dirname, config.state.stateFile);
    const runtimeDir = path.dirname(accessLogPath);
    if (!fs.existsSync(runtimeDir)) {
        fs.mkdirSync(runtimeDir, { recursive: true });
        logger.info(`Created runtime directory: ${runtimeDir}`);
    }
    // Also ensure state file parent dir exists (in case different)
    const stateDir = path.dirname(stateFilePath);
    if (!fs.existsSync(stateDir)) {
        fs.mkdirSync(stateDir, { recursive: true });
        logger.info(`Created state directory: ${stateDir}`);
    }
} catch (err) {
    console.error('Failed to ensure runtime directory exists:', err);
}

// --- Global Cache for S3 Operations and Stats ---
let globalCache = {
    airlineStats: {},
    squawkTransitions: {},
    historicalStats: {},
    s3Reads: 0,
    s3Writes: 0,
    s3Errors: 0,
    lastRead: null,
    lastWrite: null
};

// --- Position Cache (7 days of historical data in memory) ---
const positionCache = new PositionCache(s3, 
    {
        read: BUCKET_NAME,
        write: WRITE_BUCKET_NAME
    },
    {
        onLoadComplete: (positions) => {
            // Populate live memory with last 24 hours from cache
            const twentyFourHoursAgo = Date.now() - (24 * 60 * 60 * 1000);
            const recentPositions = positions.filter(p => p.timestamp >= twentyFourHoursAgo);
            
            logger.info(`[Server] Populating live memory with ${recentPositions.length} positions from cache`);
            
            // Populate positionHistory
            positionHistory = recentPositions.map(p => ({
                hex: p.hex,
                callsign: p.callsign || '',
                lat: p.lat,
                lon: p.lon,
                alt: p.alt,
                gs: p.gs,
                timestamp: p.timestamp,
                rssi: p.rssi,
                squawk: p.squawk
            }));
            positionHistory.sort((a, b) => a.timestamp - b.timestamp);
            trimPositionHistory(Date.now(), true);

            // Populate activeFlights from recent positions (last hour)
            const oneHourAgo = Date.now() - (60 * 60 * 1000);
            const veryRecentPositions = positions.filter(p => p.timestamp >= oneHourAgo);
            
            // Group by hex and create flight records
            const flightsByHex = {};
            for (const pos of veryRecentPositions) {
                if (!flightsByHex[pos.hex]) {
                    flightsByHex[pos.hex] = {
                        hex: pos.hex,
                        callsign: pos.callsign || '',
                        firstSeen: pos.timestamp,
                        lastSeen: pos.timestamp,
                        positions: []
                    };
                }
                const flight = flightsByHex[pos.hex];
                flight.firstSeen = Math.min(flight.firstSeen, pos.timestamp);
                flight.lastSeen = Math.max(flight.lastSeen, pos.timestamp);
                flight.positions.push(pos);
            }
            
            // Add to activeFlights
            for (const hex in flightsByHex) {
                const flight = flightsByHex[hex];
                if (flight.positions.length > 0) {
                    activeFlights[hex] = flight;
                }
            }
            
            logger.info(`[Server] Live memory populated: ${positionHistory.length} positions, ${Object.keys(activeFlights).length} active flights`);
            
            // Save aggregated stats to S3 now that cache is loaded
            saveAggregatedStatsToS3().catch(err => logger.error('[Server] Error saving aggregated stats after cache load:', err));
        }
    }
);

// --- In-memory state ---
let aircraftTracking = {}; // Current active aircraft (1 minute window)
let activeFlights = {}; // Active flights in progress (keyed by ICAO hex) - will be populated from cache
let positionHistory = []; // All positions from last 24 hours - will be populated from cache
let squawkTransitions = []; // Squawk code changes (since this process started; not saved in the state file)
const processStartTime = Date.now(); // trackerStartTime is restored from the state file, this is not
let lastSquawkSeen = {}; // Track last squawk per aircraft
let runningPositionCount = 0;
let trackerStartTime = Date.now();
let receiver_lat = 0.0, receiver_lon = 0.0;

const POSITION_RETENTION_MS = config.retention.positionRetentionMs;
const POSITION_SAMPLE_MS = 5000; // minimum gap between stored positions for one aircraft
const lastStoredPosition = {}; // hex -> { timestamp, squawk } of its last stored position

// positionHistory is kept sorted by timestamp (pushes are in time order; loaders sort),
// so expired/overflow entries are always at the front. Trimming with one splice every
// POSITION_TRIM_INTERVAL_MS replaces a full-array filter() on every poll, which at
// simulator scale (millions of entries) was the main CPU cost.
const MAX_POSITION_HISTORY = config.retention.maxPositionHistory || 2000000;
const POSITION_TRIM_INTERVAL_MS = 30 * 1000;
let lastPositionTrim = 0;
function trimPositionHistory(now, force = false) {
    if (!force && now - lastPositionTrim < POSITION_TRIM_INTERVAL_MS) return;
    lastPositionTrim = now;
    const cutoff = now - POSITION_RETENTION_MS;
    let drop = Math.max(0, positionHistory.length - MAX_POSITION_HISTORY);
    while (drop < positionHistory.length && positionHistory[drop].timestamp <= cutoff) drop++;
    if (drop > 0) positionHistory.splice(0, drop);
    for (const hex of Object.keys(lastStoredPosition)) {
        if (lastStoredPosition[hex].timestamp <= cutoff) delete lastStoredPosition[hex];
    }
    const squawkCutoff = now - (7 * 24 * 60 * 60 * 1000);
    squawkTransitions = squawkTransitions.filter(t => t.timestamp > squawkCutoff);
}
const GAP_MS = config.retention.gapMs;

// --- Reception Records for Visualization ---
let maxSlantRangeRecord = null; // All-time longest slant range

// --- Visualization Functions ---
function getSector(bearing) {
    // Sector 0 = 0-29°, Sector 1 = 30-59°, etc.
    return Math.floor(bearing / 30) % 12;
}

function getAltitudeZone(altitudeFt) {
    // Zone 0 = 0-4999 ft, Zone 1 = 5000-9999 ft, etc.
    if (altitudeFt < 0) return 0;
    return Math.floor(altitudeFt / 5000);
}

function updateSectorAltitudeRecords(aircraftInfo, slantDist, bearing) {
    const altitude = aircraftInfo.alt_baro || 0;
    const sector = getSector(bearing);
    const altitudeZone = getAltitudeZone(altitude);
    
    const recordKey = `${sector}_${altitudeZone}`;
    
    if (!sectorAltitudeRecords[recordKey] || slantDist > sectorAltitudeRecords[recordKey].slantDistance) {
        sectorAltitudeRecords[recordKey] = {
            aircraft: { ...aircraftInfo },
            slantDistance: slantDist,
            positionalDistance: aircraftInfo.r_dst || 'N/A',
            bearing: bearing,
            altitudeZone: altitudeZone,
            timestamp: new Date().toISOString()
        };
    }
    
    // Update max slant range
    if (!maxSlantRangeRecord || slantDist > maxSlantRangeRecord.slantDistance) {
        maxSlantRangeRecord = {
            aircraft: { ...aircraftInfo },
            slantDistance: slantDist,
            positionalDistance: aircraftInfo.r_dst || 'N/A',
            bearing: bearing,
            timestamp: new Date().toISOString()
        };
    }
}

function generateKML() {
    let kmlContent = ['<?xml version="1.0" encoding="UTF-8"?>'];
    kmlContent.push('<kml xmlns="http://www.opengis.net/kml/2.2">');
    kmlContent.push('<Document>');
    kmlContent.push('<name>PiAware Reception Records</name>');
    kmlContent.push('<description>Longest range records by sector and altitude zone</description>');
    
    // Add styles for different altitude zones
    const altitudeColors = [
        ['zone0', 'ff0000ff'], // Blue
        ['zone1', 'ff00ffff'], // Yellow  
        ['zone2', 'ff00ff00'], // Green
        ['zone3', 'ffff0000'], // Red
        ['zone4', 'ffff00ff'], // Magenta
        ['zone5', 'ffffff00'], // Cyan
        ['zone6', 'ff00a5ff'], // Orange
        ['zone7', 'ffff6600'], // Purple
        ['zone8', 'ff8000ff']  // Pink
    ];
    
    altitudeColors.forEach(([styleId, color]) => {
        kmlContent.push(`<Style id="${styleId}">`);
        kmlContent.push('<IconStyle>');
        kmlContent.push(`<color>${color}</color>`);
        kmlContent.push('<Icon><href>http://maps.google.com/mapfiles/kml/shapes/placemark_circle.png</href></Icon>');
        kmlContent.push('</IconStyle>');
        kmlContent.push('</Style>');
    });
    
    // Add receiver location
    if (receiver_lat !== 0.0 && receiver_lon !== 0.0) {
        kmlContent.push('<Placemark>');
        kmlContent.push('<name>Receiver</name>');
        kmlContent.push('<Point>');
        kmlContent.push(`<coordinates>${receiver_lon},${receiver_lat},0</coordinates>`);
        kmlContent.push('</Point>');
        kmlContent.push('</Placemark>');
    }
    
    // Add reception records
    Object.entries(sectorAltitudeRecords).forEach(([recordKey, record]) => {
        const aircraft = record.aircraft;
        const lat = aircraft.lat;
        const lon = aircraft.lon;
        
        if (!lat || !lon) return;
        
        kmlContent.push('<Placemark>');
        kmlContent.push(`<name>${aircraft.flight || aircraft.hex || 'Unknown'}</name>`);
        kmlContent.push(`<description>Sector: ${recordKey.split('_')[0]}, Alt Zone: ${record.altitudeZone}, Slant: ${record.slantDistance.toFixed(1)} nm</description>`);
        kmlContent.push(`<styleUrl>#zone${record.altitudeZone}</styleUrl>`);
        kmlContent.push('<Point>');
        kmlContent.push(`<coordinates>${lon},${lat},${(aircraft.alt_baro || 0) * 0.3048}</coordinates>`); // Convert ft to meters
        kmlContent.push('</Point>');
        kmlContent.push('</Placemark>');
    });
    
    kmlContent.push('</Document>');
    kmlContent.push('</kml>');
    
    return kmlContent.join('\n');
}

function generateHeatmapData() {
    // Generate heatmap grid data from position history
    const gridSize = 5; // 5 NM cells
    const heatmap = {};
    
    positionHistory.forEach(pos => {
        if (!pos.lat || !pos.lon) return;
        
        // Convert to grid coordinates (simplified)
        const gridX = Math.floor(pos.lon * 10); // Rough grid
        const gridY = Math.floor(pos.lat * 10);
        const key = `${gridX}_${gridY}`;
        
        if (!heatmap[key]) {
            heatmap[key] = { count: 0, lat: pos.lat, lon: pos.lon };
        }
        heatmap[key].count++;
    });
    
    return Object.values(heatmap);
}

// --- Middleware ---
// Serve a no-content response for favicon requests to avoid 404 spam in logs
app.get('/favicon.ico', (req, res) => { res.status(204).end(); });
app.use(express.static(path.join(__dirname, 'public')));
app.use(express.json());
const accessLogStream = fs.createWriteStream(path.join(__dirname, config.server.accessLogFile), { flags: 'a' });

// Use W3C Extended Log Format if enabled, otherwise use Morgan format
if (config.logging.enableW3C) {
    const { logW3C, initializeW3CLogger } = require('./lib/logger');
    initializeW3CLogger(config);
    app.use(logW3C);
} else {
    app.use(morgan(config.logging.format, { stream: accessLogStream }));
}

// --- Dedicated Dashboard Pages ---
app.get(['/dashboard/live', '/dashboard/airlines', '/dashboard/flights',
         '/dashboard/positions', '/dashboard/squawk', '/dashboard/reception',
         '/dashboard/cache'], (req, res) => {
    res.sendFile(path.join(__dirname, 'public', 'dashboard-page.html'));
});
app.get(['/live', '/dashboard/live'], (req, res) => res.sendFile(path.join(__dirname, 'public', 'live.html')));
app.get(['/airlines', '/dashboard/airlines'], (req, res) => res.sendFile(path.join(__dirname, 'public', 'airlines.html')));
app.get(['/flights', '/dashboard/flights'], (req, res) => res.sendFile(path.join(__dirname, 'public', 'flights.html')));
app.get(['/positions', '/dashboard/positions'], (req, res) => res.sendFile(path.join(__dirname, 'public', 'positions.html')));
app.get(['/squawk', '/dashboard/squawk'], (req, res) => res.sendFile(path.join(__dirname, 'public', 'squawk.html')));
app.get(['/reception', '/dashboard/reception'], (req, res) => res.sendFile(path.join(__dirname, 'public', 'reception.html')));
app.get(['/cache', '/dashboard/cache'], (req, res) => res.sendFile(path.join(__dirname, 'public', 'cache.html')));

app.get('/tracker', (req, res) => {
    res.sendFile(path.join(__dirname, 'public', 'aircraft-tracker.html'));
});

app.get('/insert-flights', (req, res) => {
    res.sendFile(path.join(__dirname, 'public', 'insert-flights.html'));
});
app.get('/arrivals-departures', (req, res) => {
    res.sendFile(path.join(__dirname, 'public', 'arrivals-departures.html'));
});
app.get('/divert', (req, res) => {
    res.sendFile(path.join(__dirname, 'public', 'divert.html'));
});
app.get('/heatmap-v2', (req, res) => {
    res.sendFile(path.join(__dirname, 'public', 'heatmap-v2.html'));
});

// --- API Routes (will be set up in initialize()) ---

// --- Helper Functions ---
// tar1090-style aircraft DB: /db/<PREFIX>.json maps hex suffix -> info.
// Each prefix file is fetched at most once (concurrent callers share the in-flight
// promise), instead of up to 3 requests per new aircraft. A miss (404/timeout) is
// cached as null; the simulator has no /db/ files, so every prefix misses there.
const dbFileCache = new Map(); // prefix -> Promise<object|null>
const DB_FILE_RETRY_MS = 10 * 60 * 1000; // retry failed (non-404) prefix fetches after this
function getDbFile(prefix) {
    let p = dbFileCache.get(prefix);
    if (p) return p;
    const url = `${PIAWARE_URL.replace('/data/aircraft.json', '')}/db/${prefix}.json`;
    p = axios.get(url, { timeout: 3000 })
        .then(r => (r.data && typeof r.data === 'object') ? r.data : null)
        .catch(err => {
            // Transient failure (timeout / connection): allow a retry later. 404: permanent miss.
            if (!(err.response && err.response.status === 404)) {
                setTimeout(() => dbFileCache.delete(prefix), DB_FILE_RETRY_MS).unref();
            }
            return null;
        });
    dbFileCache.set(prefix, p);
    return p;
}

async function getDbInfo(hex) {
    if (!hex || hex.length < 1) return null;
    for (let prefixLen = 3; prefixLen >= 1; prefixLen--) {
        if (hex.length <= prefixLen) continue;
        const prefix = hex.substring(0, prefixLen).toUpperCase();
        const suffix = hex.substring(prefixLen);
        const data = await getDbFile(prefix);
        if (data && data[suffix]) return data[suffix];
    }
    return null;
}

function calculate_distance(lat1, lon1, lat2, lon2) {
    const R = 3440.065; // Radius of Earth in nautical miles
    const toRad = (deg) => deg * Math.PI / 180;

    const lat1_rad = toRad(lat1);
    const lat2_rad = toRad(lat2);
    const delta_lat = toRad(lat2 - lat1);
    const delta_lon = toRad(lon2 - lon1);

    const a = Math.sin(delta_lat / 2) ** 2 + Math.cos(lat1_rad) * Math.cos(lat2_rad) * Math.sin(delta_lon / 2) ** 2;
    const c = 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));

    return R * c;
}

// Saves dashboard state without blocking the event loop. JSON.stringify of up to 1M
// positions in one call froze the server for ~1 s every save, so positions are
// serialized in batches with a yield to the event loop between them, streamed to a
// temp file, then atomically renamed over STATE_FILE (a kill mid-write can never
// leave a truncated state file). The output is the same JSON object as before.
const STATE_SAVE_MAX_POSITIONS = 1000000; // last 1M positions, to limit file size
const STATE_SAVE_BATCH = 20000;
let saveStateInFlight = false;
const yieldToEventLoop = () => new Promise(resolve => setImmediate(resolve));

async function saveState() {
    if (saveStateInFlight) return;
    saveStateInFlight = true;
    const tmpFile = STATE_FILE + '.tmp';
    let fh = null;
    try {
        // Snapshot now: positionHistory may be trimmed/appended while we write.
        // Position records are never mutated after they're stored, so sharing them is safe.
        const positions = positionHistory.slice(-STATE_SAVE_MAX_POSITIONS);
        const head = JSON.stringify({
            aircraftTracking,
            runningPositionCount,
            trackerStartTime,
            receiver_lat,
            receiver_lon
        });

        fh = await fs.promises.open(tmpFile, 'w');
        // head is '{...}': reopen it to append the positionHistory array as the last key
        await fh.write(head.slice(0, -1) + (head.length > 2 ? ',' : '') + '"positionHistory":[');
        for (let i = 0; i < positions.length; i += STATE_SAVE_BATCH) {
            const end = Math.min(i + STATE_SAVE_BATCH, positions.length);
            const parts = new Array(end - i);
            for (let j = i; j < end; j++) parts[j - i] = JSON.stringify(positions[j]) ?? 'null'; // match array stringify for undefined
            await fh.write((i > 0 ? ',' : '') + parts.join(','));
            await yieldToEventLoop();
        }
        await fh.write(']}');
        await fh.close();
        fh = null;
        await fs.promises.rename(tmpFile, STATE_FILE);
    } catch (error) {
        logger.error('Error saving state:', error);
        if (fh) { try { await fh.close(); } catch (e) { /* ignore */ } }
        fs.promises.unlink(tmpFile).catch(() => {});
    } finally {
        saveStateInFlight = false;
    }
}

async function saveAircraftDataToS3() {
    const aircraftToSave = Object.values(aircraftTracking);
    if (aircraftToSave.length === 0) {
        logger.debug('No aircraft data to save to S3.');
        return;
    }

    const now = new Date();
    const year = now.getUTCFullYear();
    const month = (now.getUTCMonth() + 1).toString().padStart(2, '0');
    const day = now.getUTCDate().toString().padStart(2, '0');
    const hours = now.getUTCHours().toString().padStart(2, '0');
    const minutes = now.getUTCMinutes().toString().padStart(2, '0');

    const fileName = `data/piaware_aircraft_log_${year}${month}${day}_${hours}${minutes}.json`;
    const fileContent = JSON.stringify({ aircraft: aircraftToSave });

    try {
        const command = new PutObjectCommand({
            // Save to the write bucket where current data is stored
            Bucket: WRITE_BUCKET_NAME,
            Key: fileName,
            Body: fileContent,
            ContentType: 'application/json'
        });
        await s3.send(command);
        globalCache.s3Writes = (globalCache.s3Writes || 0) + 1;
        globalCache.lastWrite = Date.now();
        logger.info(`Successfully saved ${aircraftToSave.length} aircraft records to ${fileName} in bucket ${WRITE_BUCKET_NAME}`);
    } catch (error) {
        globalCache.s3Errors = (globalCache.s3Errors || 0) + 1;
        logger.error(`Failed to save aircraft data to S3:`, error);
    }
}

async function saveAggregatedStatsToS3() {
    try {
        const now = new Date();
        const year = now.getUTCFullYear();
        const month = (now.getUTCMonth() + 1).toString().padStart(2, '0');
        const day = now.getUTCDate().toString().padStart(2, '0');
        const hours = now.getUTCHours().toString().padStart(2, '0');
        
        const fileName = `aggregated/hourly_stats_${year}${month}${day}_${hours}.json`;
        
        // Try to download existing file
        let existingData = {
            aircraft: new Set(),
            flights: new Set(),
            airlines: new Set()
        };
        
        try {
            const existing = await downloadAndParseS3File(s3, WRITE_BUCKET_NAME, fileName);
            if (existing) {
                if (Array.isArray(existing.aircraft)) {
                    existing.aircraft.forEach(hex => existingData.aircraft.add(hex));
                }
                if (Array.isArray(existing.flights)) {
                    existing.flights.forEach(flight => existingData.flights.add(flight));
                }
                if (Array.isArray(existing.airlines)) {
                    existing.airlines.forEach(airline => existingData.airlines.add(airline));
                }
                logger.debug(`Loaded existing aggregated stats: ${existingData.aircraft.size} aircraft, ${existingData.flights.size} flights, ${existingData.airlines.size} airlines`);
            }
        } catch (err) {
            // File doesn't exist yet, start fresh
            logger.debug(`No existing aggregated stats file, creating new one: ${fileName}`);
        }
        
        // Collect unique aircraft from position history
        positionHistory.forEach(pos => {
            if (pos.hex) existingData.aircraft.add(pos.hex);
            if (pos.callsign && pos.callsign.trim()) {
                const callsign = pos.callsign.trim();
                existingData.flights.add(callsign);
                // Extract airline code (skip N-numbers which are tail numbers, not airline callsigns)
                if (callsign.length >= 3 && !callsign.startsWith('N')) {
                    existingData.airlines.add(callsign.substring(0, 3).toUpperCase());
                }
            }
        });
        
        // Also add from active flights
        Object.values(activeFlights).forEach(flight => {
            if (flight.hex) existingData.aircraft.add(flight.hex);
            if (flight.callsign && flight.callsign.trim()) {
                const callsign = flight.callsign.trim();
                existingData.flights.add(callsign);
                // Extract airline code (skip N-numbers which are tail numbers, not airline callsigns)
                if (callsign.length >= 3 && !callsign.startsWith('N')) {
                    existingData.airlines.add(callsign.substring(0, 3).toUpperCase());
                }
            }
        });
        
        const aggregatedData = {
            timestamp: now.toISOString(),
            aircraft: Array.from(existingData.aircraft).sort(),
            flights: Array.from(existingData.flights).sort(),
            airlines: Array.from(existingData.airlines).sort(),
            counts: {
                aircraft: existingData.aircraft.size,
                flights: existingData.flights.size,
                airlines: existingData.airlines.size,
                positions: positionHistory.length
            }
        };
        
        const fileContent = JSON.stringify(aggregatedData);
        
        const command = new PutObjectCommand({
            Bucket: WRITE_BUCKET_NAME,
            Key: fileName,
            Body: fileContent,
            ContentType: 'application/json'
        });
        
        await s3.send(command);
        globalCache.s3Writes = (globalCache.s3Writes || 0) + 1;
        logger.info(`Saved hourly aggregated stats: ${existingData.aircraft.size} aircraft, ${existingData.flights.size} flights, ${existingData.airlines.size} airlines to ${fileName}`);
    } catch (error) {
        globalCache.s3Errors = (globalCache.s3Errors || 0) + 1;
        logger.error('Failed to save aggregated stats to S3:', error);
    }
}

async function loadState() {
    try {
        if (fs.existsSync(STATE_FILE)) {
            const data = await fs.promises.readFile(STATE_FILE, 'utf8');
            const state = JSON.parse(data);
            aircraftTracking = state.aircraftTracking || {};
            positionHistory = state.positionHistory || [];
            positionHistory.sort((a, b) => a.timestamp - b.timestamp);
            trimPositionHistory(Date.now(), true);
            runningPositionCount = state.runningPositionCount || 0;
            trackerStartTime = state.trackerStartTime || Date.now();
            receiver_lat = state.receiver_lat || 0.0;
            receiver_lon = state.receiver_lon || 0.0;
            logger.info(`Dashboard state loaded. Position history: ${positionHistory.length} records`);
        }
    } catch (error) {
        logger.error('Error loading state:', error);
    }
}

// --- S3 background jobs (run in a worker thread) ---
// Hourly position files, flight building, the hourly rollup and the airline/squawk
// aggregates download and parse many S3 files; they live in lib/s3-jobs.js and run
// in lib/s3-worker.js so they don't block the live feed, socket.io and the API.
const s3Jobs = new S3JobRunner({
    onCounters: (c) => {
        globalCache.s3Reads = (globalCache.s3Reads || 0) + (c.s3Reads || 0);
        globalCache.s3Writes = (globalCache.s3Writes || 0) + (c.s3Writes || 0);
        globalCache.s3Errors = (globalCache.s3Errors || 0) + (c.s3Errors || 0);
        if (c.lastRead) globalCache.lastRead = Math.max(globalCache.lastRead || 0, c.lastRead);
        if (c.lastWrite) globalCache.lastWrite = Math.max(globalCache.lastWrite || 0, c.lastWrite);
    }
});

function buildHourlyPositionsFromS3() {
    return s3Jobs.run('buildHourlyPositions')
        .catch(err => logger.error('Error building hourly positions from S3:', err.message));
}

function buildFlightsFromS3() {
    return s3Jobs.run('buildFlights', { receiverLat: receiver_lat, receiverLon: receiver_lon })
        .catch(err => logger.error('Error building flights from S3:', err.message));
}

function runHourlyRollup() {
    return s3Jobs.run('remakeHourlyRollup')
        .then(r => { if (r && r.lastHourlyRollup) globalCache.lastHourlyRollup = r.lastHourlyRollup; })
        .catch(err => logger.error('Hourly rollup error:', err.message));
}


// --- Helper Functions ---
function updateActiveFlights(now) {
    // Update active flights based on currently tracked aircraft
    const newActiveFlights = {};
    
    for (const hex in aircraftTracking) {
        const aircraft = aircraftTracking[hex];
        if (!aircraft.flight || aircraft.flight.trim() === '') continue;
        
        // Calculate slant range from receiver to aircraft position
        let slant_range_start = null, slant_range_end = null;
        if (receiver_lat && receiver_lon && aircraft.lat && aircraft.lon && aircraft.alt_baro) {
            const horiz_dist = calculate_distance(receiver_lat, receiver_lon, aircraft.lat, aircraft.lon);
            slant_range_start = calculate_slant_distance(horiz_dist, aircraft.alt_baro);
            slant_range_end = slant_range_start;
        }
        newActiveFlights[hex] = {
            icao: hex,
            callsign: aircraft.flight,
            registration: aircraft.registration || '',
            start_time: new Date(aircraft.firstSeen).toISOString(),
            end_time: new Date(now).toISOString(),
            start_ts: aircraft.firstSeen,
            end_ts: now,
            start_lat: aircraft.lat,
            start_lon: aircraft.lon,
            end_lat: aircraft.lat,
            end_lon: aircraft.lon,
            max_alt_ft: aircraft.alt_baro,
            max_speed_kt: aircraft.gs,
            reports: 1,
            airline_code: aircraft.flight.substring(0, 3).toUpperCase(),
            airline_name: aircraft.airline || '',
            slant_range_start,
            slant_range_end
        };
    }
    
    activeFlights = newActiveFlights;
}

// --- Visualization Functions ---
function calculate_slant_distance(horizontal_dist, altitude_ft) {
    // Convert altitude to feet, then to nautical miles for consistency
    const alt_nm = altitude_ft / 6076.12; // feet to nautical miles
    return Math.sqrt(horizontal_dist ** 2 + alt_nm ** 2);
}

function calculate_bearing(lat1, lon1, lat2, lon2) {
    const toRad = (deg) => deg * Math.PI / 180;
    const toDeg = (rad) => rad * 180 / Math.PI;
    
    const lat1_rad = toRad(lat1);
    const lat2_rad = toRad(lat2);
    const delta_lon = toRad(lon2 - lon1);
    
    const x = Math.sin(delta_lon) * Math.cos(lat2_rad);
    const y = Math.cos(lat1_rad) * Math.sin(lat2_rad) - Math.sin(lat1_rad) * Math.cos(lat2_rad) * Math.cos(delta_lon);
    
    const bearing_rad = Math.atan2(x, y);
    return (toDeg(bearing_rad) + 360) % 360; // Normalize to 0-360
}

// Sector-based altitude tracking for reception range
let sectorAltitudeRecords = {}; // {sector: {maxRange: number, maxAlt: number, count: number, lastSeen: timestamp}}

function updateSectorAltitudeRecords(aircraft, slantDist, bearing) {
    const sector = Math.floor(bearing / 10) * 10; // 10-degree sectors
    const alt = aircraft.alt_baro || 0;
    
    if (!sectorAltitudeRecords[sector]) {
        sectorAltitudeRecords[sector] = {
            maxRange: 0,
            maxAlt: 0,
            count: 0,
            lastSeen: Date.now()
        };
    }
    
    const record = sectorAltitudeRecords[sector];
    if (slantDist > record.maxRange) {
        record.maxRange = slantDist;
    }
    if (alt > record.maxAlt) {
        record.maxAlt = alt;
    }
    record.count++;
    record.lastSeen = Date.now();
}

function generateKML(positions) {
    let kml = `<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2">
  <Document>
    <name>Aircraft Tracks</name>
    <description>Real-time aircraft position tracks</description>
    
    <Style id="aircraftTrack">
      <LineStyle>
        <color>ff0000ff</color>
        <width>2</width>
      </LineStyle>
      <PolyStyle>
        <color>7f0000ff</color>
      </PolyStyle>
    </Style>
    
    <Style id="aircraftPoint">
      <IconStyle>
        <Icon>
          <href>http://maps.google.com/mapfiles/kml/shapes/airports.png</href>
        </Icon>
      </IconStyle>
    </Style>
`;

    // Group positions by aircraft
    const aircraftTracks = {};
    positions.forEach(pos => {
        if (!aircraftTracks[pos.hex]) {
            aircraftTracks[pos.hex] = {
                callsign: pos.flight || pos.hex,
                positions: []
            };
        }
        aircraftTracks[pos.hex].positions.push(pos);
    });

    // Create tracks for each aircraft
    Object.values(aircraftTracks).forEach(track => {
        if (track.positions.length < 2) return; // Need at least 2 points for a track
        
        // Sort by timestamp
        track.positions.sort((a, b) => a.timestamp - b.timestamp);
        
        // Create placemark for the track
        kml += `
    <Placemark>
      <name>${track.callsign}</name>
      <description>Aircraft track for ${track.callsign}</description>
      <styleUrl>#aircraftTrack</styleUrl>
      <LineString>
        <tessellate>1</tessellate>
        <coordinates>`;
        
        track.positions.forEach(pos => {
            kml += `${pos.lon},${pos.lat},${pos.alt || 0} `;
        });
        
        kml += `</coordinates>
      </LineString>
    </Placemark>`;
        
        // Add current position point
        const currentPos = track.positions[track.positions.length - 1];
        kml += `
    <Placemark>
      <name>${track.callsign} (current)</name>
      <styleUrl>#aircraftPoint</styleUrl>
      <Point>
        <coordinates>${currentPos.lon},${currentPos.lat},${currentPos.alt || 0}</coordinates>
      </Point>
    </Placemark>`;
    });

    kml += `
  </Document>
</kml>`;
    
    return kml;
}

function generateHeatmapData(positions, gridSize = 0.01) {
    const grid = {};
    let maxCount = 0;
    
    positions.forEach(pos => {
        if (!pos.lat || !pos.lon) return;
        
        const latKey = Math.floor(pos.lat / gridSize) * gridSize;
        const lonKey = Math.floor(pos.lon / gridSize) * gridSize;
        const key = `${latKey},${lonKey}`;
        
        if (!grid[key]) {
            grid[key] = {
                lat: latKey + gridSize / 2,
                lon: lonKey + gridSize / 2,
                count: 0,
                maxAlt: 0,
                minAlt: Infinity
            };
        }
        
        grid[key].count++;
        if (pos.alt > grid[key].maxAlt) grid[key].maxAlt = pos.alt;
        if (pos.alt < grid[key].minAlt) grid[key].minAlt = pos.alt;
        
        if (grid[key].count > maxCount) maxCount = grid[key].count;
    });
    
    const heatmap = Object.values(grid).map(cell => ({
        lat: cell.lat,
        lon: cell.lon,
        count: cell.count,
        intensity: cell.count / maxCount,
        maxAlt: cell.maxAlt,
        minAlt: cell.minAlt === Infinity ? 0 : cell.minAlt
    }));
    
    return {
        grid: heatmap,
        maxCount: maxCount,
        gridSize: gridSize,
        totalPositions: positions.length
    };
}

// --- Core Logic ---
// name -> first [code, data] entry with that name, built once per airline DB object
// (scanning ~6k entries for every aircraft on every 1 s poll was the main CPU cost).
const airlineNameIndexes = new WeakMap();
function getAirlineEntryByName(airlineDb, name) {
    let index = airlineNameIndexes.get(airlineDb);
    if (!index) {
        index = new Map();
        for (const entry of Object.entries(airlineDb)) {
            const entryName = entry[1] && entry[1].name;
            if (entryName !== undefined && !index.has(entryName)) index.set(entryName, entry);
        }
        airlineNameIndexes.set(airlineDb, index);
    }
    return index.get(name);
}

// Polled on a setInterval; skip a tick while the previous poll is still running so
// slow ticks (sim under load) can't stack up concurrent fetches and enrichment passes.
let fetchDataInFlight = false;
let adsblolNextFetchAt = 0;
let fdpsUnavailableLoggedAt = 0;

// One poll of the live source, as an axios-style { data } response.
function fetchLiveSource() {
    if (FDPS_LIVE) {
        const data = FDPS_LIVE.read();
        if (data.unavailable && Date.now() - fdpsUnavailableLoggedAt > 60000) {
            fdpsUnavailableLoggedAt = Date.now();
            logger.warn(`FDPS live source: ${data.unavailable}; is the FDPS relay running?`);
        }
        return Promise.resolve({ data });
    }
    const liveHeaders = DATA_SOURCE_PROVIDER === 'adsblol' && ADSBLOL_API_KEY
        ? { 'x-api-key': ADSBLOL_API_KEY }
        : {};
    return axios.get(PIAWARE_URL, { timeout: 5000, headers: liveHeaders });
}
const fetchData = async () => {
    if (fetchDataInFlight) return;
    if (DATA_SOURCE_PROVIDER === 'adsblol' && Date.now() < adsblolNextFetchAt) return;
    fetchDataInFlight = true;
    try {
        await fetchDataOnce();
    } finally {
        fetchDataInFlight = false;
    }
};

const fetchDataOnce = async () => {
    try {
        const [response, airlineDb, typesDb] = await Promise.all([
            fetchLiveSource(),
            getAirlineDatabase(s3, BUCKET_NAME),
            getAircraftTypesDatabase(s3, BUCKET_NAME)
        ]);

        if (!airlineDb || typeof airlineDb !== 'object' || !typesDb || typeof typesDb !== 'object') {
            logger.error('CRITICAL: Databases not loaded. Skipping data enrichment.');
            // Continue without enrichment if databases fail to load
            const liveAircraft = DATA_SOURCE_PROVIDER === 'adsblol'
                ? (response.data.ac || [])
                : (response.data.aircraft || []);
            io.emit('liveUpdate', {
                trackingCount: Object.keys(aircraftTracking).length,
                runningPositionCount,
                aircraft: liveAircraft,
                runtime: Math.floor((Date.now() - trackerStartTime) / 1000)
            });
            return;
        }

        const liveAircraft = DATA_SOURCE_PROVIDER === 'adsblol'
            ? (response.data.ac || [])
            : (response.data.aircraft || []);
        const now = Date.now();

        const enrichedAircraft = await Promise.all(liveAircraft.map(async (ac) => {
            const flight = (ac.flight || '').trim();
            const airlineCode = flight.substring(0, 3);
            let dbInfo = await getDbInfo(ac.hex);
            if (!dbInfo) dbInfo = {};

            // Lookup aircraft in OpenSky database
            const aircraftData = aircraftDB.lookup(ac.hex);
            
            // Use OpenSky data as primary source, fall back to old methods
            const registration = aircraftData?.registration 
                || ac.r 
                || dbInfo.r 
                || registration_from_hexid(ac.hex) 
                || 'N/A';
            
            const aircraft_type = aircraftData?.typecode 
                || ac.t 
                || dbInfo.t 
                || 'N/A';
            
            const aircraft_model = aircraftData?.model || null;
            
            // Lookup type information (manufacturer, body type)
            const typeInfo = aircraftTypesDB.lookup(aircraft_type);
            const manufacturer = typeInfo?.manufacturer || null;
            const bodyType = typeInfo?.bodyType || null;
            const fullModel = typeInfo?.model || aircraft_model;

            // Lookup manufacturer logo
            let manufacturerLogo = null;
            if (manufacturer) {
                // Find manufacturer code by name
                const manufacturerEntry = getAirlineEntryByName(airlineDb, manufacturer);
                if (manufacturerEntry) {
                    const [manufacturerCode, manufacturerData] = manufacturerEntry;
                    manufacturerLogo = manufacturerData.logo;
                }
            }

            // Lookup airline logo
            let airlineLogo = null;
            if (airlineCode && airlineDb[airlineCode]) {
                const airlineData = airlineDb[airlineCode];
                airlineLogo = typeof airlineData === 'string'
                    ? `/api/v2logos/${airlineCode}`
                    : (airlineData.logo || `/api/v2logos/${airlineCode}`);
            }

            return {
                ...ac,
                flight,
                airline: (airlineDb[airlineCode]?.name || airlineDb[airlineCode]) || 'N/A',
                registration,
                aircraft_type,
                aircraft_model: fullModel,
                manufacturer,
                bodyType,
                manufacturerLogo,
                airlineLogo,
                distance: (ac.lat && ac.lon && receiver_lat !== 0.0) ? calculate_distance(receiver_lat, receiver_lon, ac.lat, ac.lon).toFixed(1) : 'N/A',
            };
        }));

        enrichedAircraft.forEach(ac => {
            if (ac.lat !== undefined && ac.lon !== undefined) {
                // Calculate slant distance for reception records (only for a local receiver)
                if (DATA_SOURCE_PROVIDER !== 'fdps' && receiver_lat !== 0.0 && receiver_lon !== 0.0 && ac.alt_baro && ac.alt_baro !== 'N/A') {
                    const positionalDist = calculate_distance(receiver_lat, receiver_lon, ac.lat, ac.lon);
                    const slantDist = calculate_slant_distance(positionalDist, ac.alt_baro);
                    const bearing = calculate_bearing(receiver_lat, receiver_lon, ac.lat, ac.lon);
                    updateSectorAltitudeRecords(ac, slantDist, bearing);
                }

                // Add to 24-hour position history
                const position = {
                    hex: ac.hex,
                    flight: ac.flight,
                    lat: ac.lat,
                    lon: ac.lon,
                    alt: ac.alt_baro,
                    gs: ac.gs,
                    track: ac.track,
                    timestamp: now,
                    registration: ac.registration,
                    aircraft_type: ac.aircraft_type,
                    airline: ac.airline,
                    squawk: ac.squawk || null,
                    category: ac.category || null
                };
                // Store at most one position per aircraft per POSITION_SAMPLE_MS (or on a
                // squawk change): storing every 1 s poll for hundreds of aircraft over 24 h
                // exhausts memory and stalls the event loop in filtering and saveState.
                const lastStored = lastStoredPosition[ac.hex];
                if (!lastStored || now - lastStored.timestamp >= POSITION_SAMPLE_MS
                        || lastStored.squawk !== position.squawk) {
                    lastStoredPosition[ac.hex] = { timestamp: now, squawk: position.squawk };
                    positionHistory.push(position);
                    // Add to position cache for long-term storage
                    positionCache.addPosition(position);
                }
                
                // Track squawk code changes
                if (ac.squawk) {
                    if (lastSquawkSeen[ac.hex] && lastSquawkSeen[ac.hex] !== ac.squawk) {
                        squawkTransitions.push({
                            hex: ac.hex,
                            flight: ac.flight || '',
                            from: lastSquawkSeen[ac.hex],
                            to: ac.squawk,
                            timestamp: now,
                            altitude: ac.alt_baro ?? null
                        });
                    }
                    lastSquawkSeen[ac.hex] = ac.squawk;
                }
                
                if (!aircraftTracking[ac.hex]) {
                    // New aircraft, add firstSeen timestamp
                    aircraftTracking[ac.hex] = { ...ac, firstSeen: now, lastSeen: now };
                    runningPositionCount++;
                } else {
                    // Existing aircraft, preserve firstSeen and update lastSeen
                    aircraftTracking[ac.hex] = { ...ac, firstSeen: aircraftTracking[ac.hex].firstSeen, lastSeen: now };
                }
            }
        });

        // Update active flights based on current aircraft
        updateActiveFlights(now);
        
        // Cleanup old aircraft from active tracking (1 minute window)
        for (const hex in aircraftTracking) {
            if (now - aircraftTracking[hex].lastSeen > 60000) { // 1 minute timeout
                delete aircraftTracking[hex];
            }
        }
        
        // Drop expired positions / squawk transitions (throttled; see trimPositionHistory)
        trimPositionHistory(now);

        // Calculate RSSI/Range stats
        let maxRssi = null, minRssi = null, maxRange = null, minRange = null;
        Object.values(aircraftTracking).forEach(ac => {
            if (typeof ac.rssi === 'number') {
                if (maxRssi === null || ac.rssi > maxRssi) maxRssi = ac.rssi;
                if (minRssi === null || ac.rssi < minRssi) minRssi = ac.rssi;
            }
            if (typeof ac.distance === 'number') {
                if (maxRange === null || ac.distance > maxRange) maxRange = ac.distance;
                if (minRange === null || ac.distance < minRange) minRange = ac.distance;
            }
        });
        io.emit('liveUpdate', {
            trackingCount: Object.keys(aircraftTracking).length,
            runningPositionCount,
            aircraft: Object.values(aircraftTracking),
            runtime: Math.floor((Date.now() - trackerStartTime) / 1000),
            maxRssi,
            minRssi,
            maxRange,
            minRange,
            receiver_lat,
            receiver_lon
        });
        if (apiV2) {
            try { apiV2.publish(Object.values(aircraftTracking), now); }
            catch (e) { logger.error(`[api-v2] publish failed: ${e.message}`); }
        }

    } catch (error) {
        if (DATA_SOURCE_PROVIDER === 'adsblol' && error.response?.status === 429) {
            const retryAfter = Number(error.response.headers?.['retry-after']);
            const retryMs = Number.isFinite(retryAfter) && retryAfter > 0
                ? retryAfter * 1000
                : 15 * 60 * 1000;
            adsblolNextFetchAt = Date.now() + retryMs;
            logger.warn(`ADS-B.lol rate limit reached; next poll after ${Math.ceil(retryMs / 60000)} minutes`);
        }
        logger.error(`Fetch error: ${error.message}`);
    }
};


// --- S3 Bucket Management ---
async function ensureBucketsExist() {
    /**
     * Ensure all required S3 buckets exist, creating them if necessary.
     * This runs on server startup to prevent upload failures later.
     */
    const requiredBuckets = [
        { name: BUCKET_NAME, purpose: 'Historical read data' },
        { name: WRITE_BUCKET_NAME, purpose: 'Current write data' }
    ];
    
    logger.info('Checking S3 buckets...');
    
    for (const bucket of requiredBuckets) {
        try {
            // Try to head the bucket to check if it exists
            const headCommand = new HeadBucketCommand({ Bucket: bucket.name });
            await s3.send(headCommand);
            logger.info(`✓ Bucket exists: ${bucket.name} (${bucket.purpose})`);
        } catch (error) {
            const errorCode = error.$metadata?.httpStatusCode;
            
            if (errorCode === 404) {
                // Bucket doesn't exist, create it
                try {
                    const createCommand = new CreateBucketCommand({ Bucket: bucket.name });
                    await s3.send(createCommand);
                    logger.info(`✓ Created bucket: ${bucket.name} (${bucket.purpose})`);
                } catch (createError) {
                    logger.error(`✗ Error creating bucket ${bucket.name}: ${createError.message}`);
                    throw createError;
                }
            } else if (errorCode === 403) {
                logger.error(`✗ Permission denied accessing bucket ${bucket.name}. Check S3 credentials.`);
                throw error;
            } else {
                logger.error(`✗ Error checking bucket ${bucket.name}: ${error.message}`);
                throw error;
            }
        }
    }
    
    logger.info('All S3 buckets verified and ready');
}

// --- Initialization ---
async function initialize() {
    await loadState();

    if (String(process.env.FDPS_ENABLED || config.fdps?.enabled || 'false').toLowerCase() === 'true') {
        const relay = spawn(process.execPath, [path.join(__dirname, 'tools', 'fdps-relay.js')], {
            cwd: __dirname,
            stdio: ['ignore', 'ignore', 'ignore'],
        });
        relay.on('exit', (code, signal) => {
            logger.warn(`FDPS relay exited: code=${code} signal=${signal || 'none'}`);
        });
        logger.info('FAA FDPS relay started');
    }
    
    // Ensure S3 buckets exist before any operations
    try {
        await ensureBucketsExist();
    } catch (error) {
        logger.error('Failed to verify/create S3 buckets. Server cannot start.');
        process.exit(1);
    }
    
    if (REMOTE_PROVIDER) {
        receiver_lat = Number(config.dataSource.receiverLat || 0);
        receiver_lon = Number(config.dataSource.receiverLon || 0);
        if (receiver_lat && receiver_lon) {
            logger.info(`${DATA_SOURCE_PROVIDER === 'fdps' ? 'FAA FDPS' : 'adsb.lol'} coverage center: ${receiver_lat}, ${receiver_lon}`);
        }
        if (FDPS_LIVE) {
            const { near, maxAgeSec } = FDPS_LIVE.filters;
            logger.info(`FAA FDPS live source: ${near ? `within ${near.radiusNm} nm` : 'whole feed'}, reports up to ${maxAgeSec} s old`);
            if (String(process.env.FDPS_ENABLED || config.fdps?.enabled || 'false').toLowerCase() !== 'true') {
                logger.warn('dataSource.provider is fdps but the FDPS relay is not enabled (FDPS_ENABLED or fdps.enabled); no aircraft will appear');
            }
            // FAA CIFP nav data for drawing FDPS routes: loaded (or built from tools/CIFP_YYMMDD.zip)
            // now rather than on the first flight plan request, and checked hourly for a new cycle.
            const navDb = defaultNavDb({ log: message => logger.info(message) });
            const current = navDb.refresh();
            if (current) logger.info(`FDPS routes: ${describeNavDb(current)}`);
            else logger.warn(`FDPS routes will have no waypoints: no CIFP zip in tools/. Download the current cycle from ${CIFP_PAGE} and save it in tools/ as CIFP_YYMMDD.zip`);
            setInterval(() => navDb.refresh(), 60 * 60 * 1000).unref();
        }
    } else {
        try {
            const receiverUrl = PIAWARE_URL.replace('/data/aircraft.json', '/data/receiver.json');
            const response = await axios.get(receiverUrl, { timeout: 5000 });
            receiver_lat = response.data.lat || 0.0;
            receiver_lon = response.data.lon || 0.0;
            logger.info(`Receiver at: ${receiver_lat}, ${receiver_lon}`);
        } catch (error) {
            logger.warn(`Receiver fetch error: ${error.message}`);
        }
    }
    
    // Pass in-memory state to API routes for live endpoints
    const getInMemoryState = () => ({
        aircraftTracking,
        activeFlights,
        squawkTransitions,
        positionHistory,
        runningPositionCount,
        trackerStartTime,
        receiver_lat,
        receiver_lon,
        sectorAltitudeRecords,
        serverStart: trackerStartTime,
        processStart: processStartTime,
    });
    // Use BUCKET_NAME for read-only (historical) endpoints, WRITE_BUCKET_NAME for write endpoints
    setupApiRoutes(app, s3, BUCKET_NAME, WRITE_BUCKET_NAME, getInMemoryState, globalCache, positionCache); // Pass positionCache for fast position lookups
    // API v2: compact REST under /api/v2 plus pushed deltas on socket.io namespace /v2
    apiV2 = setupApiV2({ app, io, positionCache, logger });

    // --- Startup: Compare minute vs hourly file position counts in write bucket ---
    if (process.env.NODE_ENV !== 'test') {
        (async () => {
            try {
                const minuteFiles = await listS3Files(s3, WRITE_BUCKET_NAME, 'data/piaware_aircraft_log');
                const hourlyFiles = await listS3Files(s3, WRITE_BUCKET_NAME, 'data/hourly/positions_');
                let minuteCount = 0, hourlyCount = 0;
                for (const file of minuteFiles) {
                    try {
                        const data = await downloadAndParseS3File(s3, WRITE_BUCKET_NAME, file.Key);
                        if (Array.isArray(data)) minuteCount += data.length;
                        else if (data) minuteCount++;
                    } catch {}
                }
                for (const file of hourlyFiles) {
                    try {
                        const data = await downloadAndParseS3File(s3, WRITE_BUCKET_NAME, file.Key);
                        if (Array.isArray(data)) hourlyCount += data.length;
                        else if (data) hourlyCount++;
                    } catch {}
                }
                const logMsg = `[startup] Write bucket: Minute files ${minuteFiles.length} files, ${minuteCount} positions | Hourly files ${hourlyFiles.length} files, ${hourlyCount} positions`;
                console.log(logMsg);
                fs.appendFileSync('startup-bucket-compare.log', logMsg + '\n');
            } catch (err) {
                console.warn('[startup] Error comparing minute/hourly file positions:', err.message);
            }
        })();
    }

    // --- Startup: Compare read/write bucket position counts ---
    if (process.env.NODE_ENV !== 'test') {
        (async () => {
            try {
                const readFiles = await listS3Files(s3, BUCKET_NAME, 'data/piaware_aircraft_log');
                const writeFiles = await listS3Files(s3, WRITE_BUCKET_NAME, 'data/piaware_aircraft_log');
                let readCount = 0, writeCount = 0;
                for (const file of readFiles) {
                    try {
                        const data = await downloadAndParseS3File(s3, BUCKET_NAME, file.Key);
                        if (Array.isArray(data)) readCount += data.length;
                        else if (data) readCount++;
                    } catch {}
                }
                for (const file of writeFiles) {
                    try {
                        const data = await downloadAndParseS3File(s3, WRITE_BUCKET_NAME, file.Key);
                        if (Array.isArray(data)) writeCount += data.length;
                        else if (data) writeCount++;
                    } catch {}
                }
                const logMsg = `[startup] Read bucket: ${readFiles.length} files, ${readCount} positions | Write bucket: ${writeFiles.length} files, ${writeCount} positions`;
                console.log(logMsg);
                fs.appendFileSync('startup-bucket-compare.log', logMsg + '\n');
            } catch (err) {
                console.warn('[startup] Error comparing read/write bucket positions:', err.message);
            }
        })();
    }

    // --- Startup: Compare read/write bucket file counts ---
    if (process.env.NODE_ENV !== 'test') {
        (async () => {
            try {
                const readFiles = await listS3Files(s3, BUCKET_NAME, 'data/piaware_aircraft_log');
                const writeFiles = await listS3Files(s3, WRITE_BUCKET_NAME, 'data/piaware_aircraft_log');
                console.log(`[startup] Read bucket: ${readFiles.length} files, Write bucket: ${writeFiles.length} files`);
            } catch (err) {
                console.warn('[startup] Error comparing read/write bucket files:', err.message);
            }
        })();
    }

    // Background jobs to compute heavy aggregations and populate globalCache
    let aggRunning = { airlines: false, squawk: false, historical: false };

    const runAirlineAgg = async () => {
        if (aggRunning.airlines) return;
        aggRunning.airlines = true;
        try {
            const data = await s3Jobs.run('airlineStats', { windows: ['1h', '6h', '24h'] });
            if (data) Object.assign(globalCache.airlineStats, data);
        } catch (err) {
            logger.error('Airline aggregator error:', err);
        } finally {
            aggRunning.airlines = false;
        }
    };

    const runSquawkAgg = async () => {
        if (aggRunning.squawk) return;
        aggRunning.squawk = true;
        try {
            const data = await s3Jobs.run('squawkTransitions', { hours: [1, 6, 24] });
            if (data) Object.assign(globalCache.squawkTransitions, data);
        } catch (err) {
            logger.error('Squawk aggregator error:', err);
        } finally {
            aggRunning.squawk = false;
        }
    };

    const runHistoricalAgg = async () => {
        if (aggRunning.historical) return;
        aggRunning.historical = true;
        try {
            const hours = 168; const resolution = 60;
            const key = `h${hours}_r${resolution}`;
            const data = await computeHistoricalStatsData(s3, BUCKET_NAME, hours, resolution, getInMemoryState);
            globalCache.historicalStats[key] = data;
        } catch (err) {
            logger.error('Historical aggregator error:', err);
        } finally {
            aggRunning.historical = false;
        }
    };

    // Schedule background jobs
    runAirlineAgg();
    runSquawkAgg();
    runHistoricalAgg();
    setInterval(runAirlineAgg, config.backgroundJobs.aggregateAirlinesInterval);
    setInterval(runSquawkAgg, config.backgroundJobs.aggregateSquawkInterval);
    setInterval(runHistoricalAgg, config.backgroundJobs.aggregateHistoricalInterval);

    fetchData();
    setInterval(fetchData, config.backgroundJobs.fetchDataInterval);
    setInterval(saveState, config.backgroundJobs.saveStateInterval);
    setInterval(saveAircraftDataToS3, config.backgroundJobs.saveAircraftDataInterval);
    setInterval(buildFlightsFromS3, config.backgroundJobs.buildFlightsInterval);
    setInterval(buildHourlyPositionsFromS3, config.backgroundJobs.buildHourlyPositionsInterval);
    setInterval(runHourlyRollup, config.backgroundJobs.remakeHourlyRollupInterval);
    
    // Initial builds
    setTimeout(() => buildFlightsFromS3(), config.initialJobDelays.buildFlightsDelay);
    setTimeout(() => buildHourlyPositionsFromS3(), config.initialJobDelays.buildHourlyPositionsDelay);
    setTimeout(runHourlyRollup, config.initialJobDelays.remakeHourlyRollupDelay);
}

initialize();

io.on('connection', (socket) => {
    logger.info('Client connected');
    socket.on('disconnect', () => logger.info('Client disconnected'));
});

server.listen(PORT, () => logger.info(`Server on port ${PORT}`));
