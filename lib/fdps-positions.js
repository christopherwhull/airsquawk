/**
 * FAA FDPS position reports: recent tracks per flight and current-position queries.
 *
 * Positions come from FIXM track messages (TH, HZ) as parsed by lib/fdps-parser.js. Tracks are kept
 * per flight plan key (the GUFI, see lib/fdps-flightplans.js) as compact arrays
 * [epochSeconds, lat, lon, altitudeFt, speedKt, trackDeg] so a snapshot of thousands of flights
 * stays small.
 */

const MINUTE = 60 * 1000;
const EARTH_RADIUS_NM = 3440.065;

function timeValue(iso) {
    const value = iso ? Date.parse(iso) : NaN;
    return Number.isFinite(value) ? value : null;
}

function round(value, places) {
    if (typeof value !== 'number' || !Number.isFinite(value)) return null;
    const factor = 10 ** places;
    return Math.round(value * factor) / factor;
}

function distanceNm(lat1, lon1, lat2, lon2) {
    const toRad = Math.PI / 180;
    const dLat = (lat2 - lat1) * toRad;
    const dLon = (lon2 - lon1) * toRad;
    const a = Math.sin(dLat / 2) ** 2 + Math.cos(lat1 * toRad) * Math.cos(lat2 * toRad) * Math.sin(dLon / 2) ** 2;
    return 2 * EARTH_RADIUS_NM * Math.asin(Math.min(1, Math.sqrt(a)));
}

function pointToObject(point) {
    const [t, lat, lon, altitudeFt, speedKt, trackDeg] = point;
    const object = { time: new Date(t * 1000).toISOString(), lat, lon };
    if (altitudeFt !== null && altitudeFt !== undefined) object.altitudeFt = altitudeFt;
    if (speedKt !== null && speedKt !== undefined) object.speedKt = speedKt;
    if (trackDeg !== null && trackDeg !== undefined) object.trackDeg = trackDeg;
    return object;
}

class TrackStore {
    /**
     * windowMs: how much history to keep per flight; spacingMs: minimum time between kept points
     * (FDPS reports en-route tracks every few seconds, often from more than one Center).
     */
    constructor({ windowMs = 60 * MINUTE, spacingMs = 30 * 1000, maxPoints = 240 } = {}) {
        this.windowMs = windowMs;
        this.spacingMs = spacingMs;
        this.maxPoints = maxPoints;
        this.tracks = new Map();
    }

    get size() {
        return this.tracks.size;
    }

    /** Adds a position ({ lat, lon, time, altitudeFt, speedKt, trackDeg }); returns true if kept. */
    add(key, position) {
        if (!key || !position) return false;
        const time = timeValue(position.time);
        if (time === null || !Number.isFinite(position.lat) || !Number.isFinite(position.lon)) return false;

        const point = [
            Math.round(time / 1000),
            round(position.lat, 5),
            round(position.lon, 5),
            position.altitudeFt ?? null,
            position.speedKt ?? null,
            position.trackDeg ?? null,
        ];
        let track = this.tracks.get(key);
        if (!track) {
            track = [];
            this.tracks.set(key, track);
        }
        const last = track[track.length - 1];
        // Skips repeats, late reports older than the last point, and points closer than spacingMs.
        if (last && (point[0] - last[0]) * 1000 < this.spacingMs) return false;

        track.push(point);
        const cutoff = point[0] - this.windowMs / 1000;
        let drop = 0;
        while (drop < track.length && track[drop][0] < cutoff) drop++;
        drop = Math.max(drop, track.length - this.maxPoints);
        if (drop > 0) track.splice(0, drop);
        return true;
    }

    /** The track for a key as point objects, oldest first. */
    get(key) {
        return (this.tracks.get(key) || []).map(pointToObject);
    }

    /** Drops points older than the window, empty tracks, and tracks whose key is not in keepKeys. */
    prune(now = Date.now(), keepKeys = null) {
        const cutoff = (now - this.windowMs) / 1000;
        let removed = 0;
        for (const [key, track] of this.tracks) {
            let drop = 0;
            while (drop < track.length && track[drop][0] < cutoff) drop++;
            if (drop > 0) track.splice(0, drop);
            if (!track.length || (keepKeys && !keepKeys.has(key))) {
                this.tracks.delete(key);
                removed++;
            }
        }
        return removed;
    }

    snapshot() {
        return {
            provider: 'faa-fdps',
            generatedAt: new Date().toISOString(),
            windowMinutes: this.windowMs / MINUTE,
            spacingSeconds: this.spacingMs / 1000,
            count: this.tracks.size,
            tracks: Object.fromEntries(this.tracks),
        };
    }

    load(snapshot, now = Date.now()) {
        if (!snapshot || typeof snapshot.tracks !== 'object' || snapshot.tracks === null) return 0;
        for (const [key, track] of Object.entries(snapshot.tracks)) {
            if (Array.isArray(track) && track.length) this.tracks.set(key, track);
        }
        this.prune(now);
        return this.tracks.size;
    }
}

/**
 * Parses position query filters. Returns { filters } or { error }.
 *   bbox=minLat,minLon,maxLat,maxLon   or   lat=..&lon=..&radiusNm=.. (radius default 250)
 *   maxAge seconds (default 120, 0 for any age)
 */
function parsePositionQuery(query = {}) {
    const filters = { maxAgeSec: 120 };
    if (query.maxAge !== undefined && query.maxAge !== '') {
        const maxAge = Number(query.maxAge);
        if (!Number.isFinite(maxAge) || maxAge < 0) return { error: 'maxAge must be a number of seconds, 0 or more' };
        filters.maxAgeSec = maxAge;
    }
    if (query.bbox) {
        const parts = String(query.bbox).split(',').map(Number);
        if (parts.length !== 4 || parts.some(n => !Number.isFinite(n))) {
            return { error: 'bbox must be minLat,minLon,maxLat,maxLon' };
        }
        const [minLat, minLon, maxLat, maxLon] = parts;
        if (minLat > maxLat || minLon > maxLon) return { error: 'bbox minimums must not exceed maximums' };
        filters.bbox = { minLat, minLon, maxLat, maxLon };
    }
    if (query.lat !== undefined || query.lon !== undefined) {
        const lat = Number(query.lat);
        const lon = Number(query.lon);
        const radiusNm = query.radiusNm === undefined || query.radiusNm === '' ? 250 : Number(query.radiusNm);
        if (!Number.isFinite(lat) || !Number.isFinite(lon) || Math.abs(lat) > 90 || Math.abs(lon) > 180) {
            return { error: 'lat and lon must both be given as valid coordinates' };
        }
        if (!Number.isFinite(radiusNm) || radiusNm <= 0) return { error: 'radiusNm must be more than 0' };
        filters.near = { lat, lon, radiusNm };
    }
    return { filters };
}

/**
 * Current positions from flight plan records (lib/fdps-flightplans.js), newest report first.
 * hex is the ICAO address in lower case, as ADS-B sources report it, when FDPS has sent one.
 */
function currentPositions(flights, { bbox, near, maxAgeSec = 120 } = {}, now = Date.now()) {
    const positions = [];
    for (const record of flights) {
        const position = record.position;
        if (!position || !Number.isFinite(position.lat) || !Number.isFinite(position.lon)) continue;
        const time = timeValue(position.time);
        const ageSeconds = time === null ? null : Math.max(0, Math.round((now - time) / 1000));
        if (maxAgeSec > 0 && (ageSeconds === null || ageSeconds > maxAgeSec)) continue;
        if (bbox && (position.lat < bbox.minLat || position.lat > bbox.maxLat ||
            position.lon < bbox.minLon || position.lon > bbox.maxLon)) continue;
        let distance = null;
        if (near) {
            distance = distanceNm(near.lat, near.lon, position.lat, position.lon);
            if (distance > near.radiusNm) continue;
        }
        positions.push(Object.fromEntries(Object.entries({
            gufi: record.gufi,
            callsign: record.callsign,
            hex: record.aircraftAddress ? record.aircraftAddress.toLowerCase() : null,
            lat: position.lat,
            lon: position.lon,
            altitudeFt: position.altitudeFt,
            speedKt: position.speedKt,
            trackDeg: position.trackDeg,
            time: position.time,
            ageSeconds,
            distanceNm: distance === null ? null : round(distance, 1),
            departure: record.departure,
            arrival: record.arrival,
            aircraftType: record.aircraftType,
            status: record.status,
            centre: record.centre,
        }).filter(([, value]) => value !== null && value !== undefined)));
    }
    return positions.sort((a, b) => (a.ageSeconds ?? Infinity) - (b.ageSeconds ?? Infinity));
}

module.exports = { TrackStore, parsePositionQuery, currentPositions, distanceNm, pointToObject };
