'use strict';
/**
 * AirSquawk API v2
 *
 * A separate, versioned code path for clients that want compact payloads and
 * pushed updates instead of polling. The v1 routes in api-routes.js are untouched.
 *
 * REST (all responses carry `X-API-Version`):
 *   GET /api/v2                     version + endpoint list
 *   GET /api/v2/live                snapshot of all live aircraft
 *   GET /api/v2/heatmap?hours=24    density grid, flat [latIdx, lonIdx, count, ...]
 *   GET /api/v2/track/:hex?minutes=60  one aircraft's track, flat [t, lat, lon, alt, ...]
 *
 * Socket.io namespace `/v2`:
 *   server -> client  'snapshot'  { v, seq, t, aircraft: [ac...] }          on connect / on 'resync'
 *   server -> client  'delta'     { v, seq, t, upd: [partial ac...], del: [hex...] }  every poll tick
 *                     each `upd` entry is { h, ...only the fields that changed }; a new
 *                     aircraft arrives as a full record. Merge it into what you hold.
 *   client -> server  'resync'    ask for a fresh snapshot (e.g. after a seq gap)
 *
 * Aircraft record (short keys to keep frames small):
 *   h hex, f callsign, la lat, lo lon, a altitude ft (or "ground"), g groundspeed kt,
 *   t track deg, vr vertical rate fpm, s squawk, ty type code, r registration,
 *   al airline, c category, ts last-seen ms
 */

const API_V2_VERSION = '2.0.0';

// Heatmap cell size: one nautical mile in degrees (same grid as v1, so counts match)
const CELL_DEG = 1.852 / 111;
const HEATMAP_TTL_MS = 60 * 1000;
const HEATMAP_MAX_HOURS = 24 * 31;
const HEATMAP_CHUNK = 100000; // positions per slice before yielding to the event loop

const yieldToEventLoop = () => new Promise(resolve => setImmediate(resolve));
const round5 = n => (typeof n === 'number' ? Math.round(n * 1e5) / 1e5 : null);

function compactAircraft(ac, seenAt) {
    const alt = ac.alt_baro !== undefined ? ac.alt_baro : (ac.alt_geom !== undefined ? ac.alt_geom : ac.alt);
    const rec = {
        h: ac.hex,
        f: (ac.flight || '').trim() || null,
        la: round5(ac.lat),
        lo: round5(ac.lon),
        a: alt === undefined ? null : alt,
        g: typeof ac.gs === 'number' ? Math.round(ac.gs) : null,
        t: typeof ac.track === 'number' ? Math.round(ac.track * 10) / 10 : null,
        vr: typeof ac.baro_rate === 'number' ? ac.baro_rate : (typeof ac.geom_rate === 'number' ? ac.geom_rate : null),
        s: ac.squawk || null,
        ty: ac.aircraft_type && ac.aircraft_type !== 'N/A' ? ac.aircraft_type : (ac.t || null),
        r: ac.registration && ac.registration !== 'N/A' ? ac.registration : (ac.r || null),
        al: ac.airline && ac.airline !== 'N/A' ? ac.airline : null,
        c: ac.category || null,
        ts: ac.lastSeen || seenAt
    };
    return rec;
}

// Fields compared between ticks. A delta record carries `h` plus only the fields that
// changed, so the static ones (callsign, type, registration, airline) cost nothing after
// the first frame. `ts` is not diffed: clients take it from the frame's `t`.
const DIFF_FIELDS = ['f', 'la', 'lo', 'a', 'g', 't', 'vr', 's', 'ty', 'r', 'al', 'c'];

function diffRecord(prev, rec) {
    if (!prev) return rec; // new aircraft: send everything
    let out = null;
    for (const k of DIFF_FIELDS) {
        if (prev[k] !== rec[k]) {
            if (!out) out = { h: rec.h };
            out[k] = rec[k];
        }
    }
    return out;
}

function setupApiV2({ app, io, positionCache, logger = console }) {
    // ---- live state (fed by publish() once per server poll tick) ----
    let seq = 0;
    let lastPublishAt = 0;
    const current = new Map();    // hex -> latest compact record (what a snapshot sends)

    const nsp = io.of('/v2');

    function snapshotPayload() {
        return { v: API_V2_VERSION, seq, t: lastPublishAt, aircraft: Array.from(current.values()) };
    }

    nsp.on('connection', (socket) => {
        socket.emit('snapshot', snapshotPayload());
        socket.on('resync', () => socket.emit('snapshot', snapshotPayload()));
    });

    /**
     * Called by the server after each poll with the full set of tracked aircraft.
     * Computes what changed since the last call and pushes one 'delta' to all v2 clients.
     */
    function publish(aircraftList, now = Date.now()) {
        const upd = [];
        const seen = new Set();
        for (const ac of aircraftList) {
            if (!ac || !ac.hex || typeof ac.lat !== 'number' || typeof ac.lon !== 'number') continue;
            const rec = compactAircraft(ac, now);
            seen.add(rec.h);
            const change = diffRecord(current.get(rec.h), rec);
            if (change) upd.push(change);
            current.set(rec.h, rec);
        }
        const del = [];
        for (const hex of current.keys()) {
            if (!seen.has(hex)) del.push(hex);
        }
        for (const hex of del) current.delete(hex);

        seq++;
        lastPublishAt = now;
        // Skip the encode entirely when nobody is listening; seq still advances so a
        // client connecting later starts from the snapshot it gets on connect.
        // An empty delta is still sent: it doubles as a heartbeat and keeps seq contiguous.
        if (nsp.sockets.size > 0) {
            nsp.emit('delta', { v: API_V2_VERSION, seq, t: now, upd, del });
        }
    }

    // ---- heatmap grid cache ----
    const heatCache = new Map();   // hours -> { at, body, etag }
    const heatInFlight = new Map(); // hours -> Promise

    async function buildHeatmap(hours) {
        const started = Date.now();
        const positions = positionCache ? positionCache.getPositionsByTimeWindow(hours) : [];
        const counts = new Map();
        for (let i = 0; i < positions.length; i += HEATMAP_CHUNK) {
            const end = Math.min(i + HEATMAP_CHUNK, positions.length);
            for (let j = i; j < end; j++) {
                const p = positions[j];
                const lat = p.lat, lon = p.lon;
                if (typeof lat !== 'number' || typeof lon !== 'number') continue;
                const li = Math.floor(lat / CELL_DEG);
                const lo = Math.floor(lon / CELL_DEG);
                // lon index is within +-10800, so this packs both into one exact integer
                const key = li * 65536 + (lo + 32768);
                counts.set(key, (counts.get(key) || 0) + 1);
            }
            if (end < positions.length) await yieldToEventLoop();
        }
        const cells = new Array(counts.size * 3);
        let k = 0, maxCount = 0;
        for (const [key, n] of counts) {
            const li = Math.floor(key / 65536);
            const lo = key - li * 65536 - 32768;
            cells[k++] = li; cells[k++] = lo; cells[k++] = n;
            if (n > maxCount) maxCount = n;
        }
        const generatedAt = Date.now();
        const body = JSON.stringify({
            v: API_V2_VERSION,
            hours,
            cellDeg: CELL_DEG,
            generatedAt,
            buildMs: generatedAt - started,
            total: positions.length,
            cellCount: counts.size,
            maxCount,
            cells
        });
        return { at: generatedAt, body, etag: `W/"v2-heat-${hours}-${generatedAt}"` };
    }

    function rebuildHeatmap(hours) {
        if (heatInFlight.has(hours)) return heatInFlight.get(hours);
        const p = buildHeatmap(hours)
            .then(result => { heatCache.set(hours, result); return result; })
            .finally(() => heatInFlight.delete(hours));
        heatInFlight.set(hours, p);
        return p;
    }

    // Stale-while-revalidate: past the TTL, answer from the last grid at once
    // and rebuild in the background, so a page load never waits on a rebuild
    // (which can stretch to tens of seconds when other work holds the event loop).
    // Only the very first request for a window waits for a build.
    function getHeatmap(hours) {
        const cached = heatCache.get(hours);
        if (cached) {
            if (Date.now() - cached.at >= HEATMAP_TTL_MS) {
                rebuildHeatmap(hours).catch(err => logger.error && logger.error('[api-v2] heatmap rebuild failed:', err));
            }
            return Promise.resolve(cached);
        }
        return rebuildHeatmap(hours);
    }

    // ---- routes ---- (inline descriptions: see lib/route-docs.js)
    require('./route-docs').installRouteDocs(app);
    app.use('/api/v2', (req, res, next) => {
        res.set('X-API-Version', API_V2_VERSION);
        next();
    });

    app.get('/api/v2', {
        summary: 'API v2 index: version, endpoints and socket.io events',
        tags: ['v2'],
        example: { api: 'v2', version: API_V2_VERSION, endpoints: ['GET /api/v2/live'], socket: { namespace: '/v2' } },
    }, (req, res) => {
        res.json({
            api: 'v2',
            version: API_V2_VERSION,
            endpoints: [
                'GET /api/v2/live',
                'GET /api/v2/heatmap?hours=24',
                'GET /api/v2/track/:hex?minutes=60'
            ],
            socket: { namespace: '/v2', serverEvents: ['snapshot', 'delta'], clientEvents: ['resync'] }
        });
    });

    app.get('/api/v2/live', {
        summary: 'Live aircraft snapshot in compact v2 form (same payload as the socket snapshot event)',
        tags: ['v2'],
    }, (req, res) => {
        res.json(snapshotPayload());
    });

    app.get('/api/v2/heatmap', {
        summary: 'Heatmap grid as a flat cells array (ETag; 304 when unchanged)',
        tags: ['v2'],
        query: { hours: `lookback in hours (default 24, max ${HEATMAP_MAX_HOURS})` },
        responses: { 304: 'Not modified', 500: 'Failed to build heatmap' },
    }, async (req, res) => {
        try {
            let hours = parseInt(req.query.hours || '24', 10);
            if (!Number.isFinite(hours) || hours < 1) hours = 24;
            hours = Math.min(hours, HEATMAP_MAX_HOURS);
            const result = await getHeatmap(hours);
            // Our own cheap ETag stops Express hashing a multi-MB body on every request.
            res.set('ETag', result.etag);
            res.set('Cache-Control', 'no-cache');
            if (req.fresh) return res.status(304).end();
            res.type('application/json').send(result.body);
        } catch (err) {
            logger.error('[api-v2] heatmap failed:', err);
            res.status(500).json({ v: API_V2_VERSION, error: 'Failed to build heatmap' });
        }
    });

    app.get('/api/v2/track/:hex', {
        summary: 'Track for one aircraft as a flat points array: t, lat, lon, alt repeated (stride 4)',
        tags: ['v2'],
        params: { hex: 'ICAO hex, 6-7 characters' },
        query: { minutes: 'lookback in minutes (default 60, max 1440)' },
        example: { v: API_V2_VERSION, hex: 'a1b2c3', minutes: 60, stride: 4, fields: ['t', 'lat', 'lon', 'alt'], points: [] },
        responses: { 400: 'Bad hex' },
    }, (req, res) => {
        const hex = (req.params.hex || '').toLowerCase();
        if (!/^[0-9a-f~]{6,7}$/.test(hex)) {
            return res.status(400).json({ v: API_V2_VERSION, error: 'Bad hex' });
        }
        const minutes = Math.min(Math.max(parseInt(req.query.minutes || '60', 10) || 60, 1), 24 * 60);
        const list = positionCache ? positionCache.getAircraftPositions(hex) : [];
        const cutoff = Date.now() - minutes * 60 * 1000;
        // per-hex lists are oldest-first: binary-search the first point inside the window
        let lo = 0, hi = list.length;
        while (lo < hi) {
            const mid = (lo + hi) >>> 1;
            if (list[mid].timestamp < cutoff) lo = mid + 1; else hi = mid;
        }
        const points = [];
        for (let i = lo; i < list.length; i++) {
            const p = list[i];
            points.push(p.timestamp, round5(p.lat), round5(p.lon), typeof p.alt === 'number' ? p.alt : null);
        }
        // Include the live fix too, which may be newer than the last stored (sampled) point.
        const live = current.get(hex);
        if (live && (!list.length || live.ts > list[list.length - 1].timestamp)) {
            points.push(live.ts, live.la, live.lo, typeof live.a === 'number' ? live.a : null);
        }
        res.json({ v: API_V2_VERSION, hex, minutes, stride: 4, fields: ['t', 'lat', 'lon', 'alt'], points });
    });

    logger.info && logger.info(`[api-v2] ready: REST /api/v2, socket namespace /v2 (v${API_V2_VERSION})`);
    return { publish, version: API_V2_VERSION };
}

module.exports = { setupApiV2, API_V2_VERSION, _compactAircraftForTest: compactAircraft, _diffRecordForTest: diffRecord };
