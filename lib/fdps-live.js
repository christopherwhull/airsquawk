/**
 * FAA FDPS as the dashboard's live data source (dataSource.provider 'fdps').
 *
 * tools/fdps-relay.js writes runtime/fdps-flightplans.json; this module turns its records into
 * PiAware aircraft.json-style aircraft for the dashboard's normal pipeline (live maps, heatmaps,
 * flights, S3 position history), and into simulator-style flight plans for the flight plan panels.
 */

const fs = require('fs');
const { currentPositions } = require('./fdps-positions');
const { findFlightPlans } = require('./fdps-flightplans');
const { expandNasRoute, distanceNm } = require('./nas-route');

function timeValue(iso) {
    const value = iso ? Date.parse(iso) : NaN;
    return Number.isFinite(value) ? value : 0;
}

/**
 * The dashboard's aircraft id for an FDPS flight: the ICAO address in lower case when FDPS has
 * sent one, otherwise '~' and the first six hex digits of the GUFI. PiAware marks non-ICAO
 * addresses (TIS-B) with '~' the same way, so these get no aircraft-database match.
 */
function fdpsHex(record) {
    if (record.aircraftAddress && /^[0-9a-f]{6}$/i.test(record.aircraftAddress)) {
        return record.aircraftAddress.toLowerCase();
    }
    const digits = String(record.gufi || record.key || '').replace(/[^0-9a-f]/gi, '').toLowerCase();
    return digits ? `~${digits.slice(0, 6)}` : null;
}

/**
 * Aircraft with a fresh position, filtered like currentPositions ({ near, bbox, maxAgeSec }),
 * in aircraft.json form. Extra FDPS details ride along under `fdps`.
 */
function toAircraft(records, filters = {}, now = Date.now()) {
    const byGufi = new Map(records.filter(r => r.gufi).map(r => [r.gufi, r]));
    const aircraft = [];
    const seen = new Set();
    for (const position of currentPositions(records, filters, now)) {
        const record = byGufi.get(position.gufi);
        if (!record) continue;
        const hex = fdpsHex(record);
        // Freshest report first, so a duplicate id keeps the newest flight.
        if (!hex || seen.has(hex)) continue;
        seen.add(hex);
        const ac = {
            hex,
            type: 'fdps',
            flight: record.callsign || '',
            lat: position.lat,
            lon: position.lon,
            alt_baro: position.altitudeFt,
            gs: position.speedKt,
            track: position.trackDeg,
            squawk: record.beaconCode,
            r: record.registration,
            t: record.aircraftType,
            seen: position.ageSeconds,
            seen_pos: position.ageSeconds,
            fdps: {
                gufi: record.gufi,
                departure: record.departure,
                arrival: record.arrival,
                status: record.status,
                centre: record.centre,
            },
        };
        aircraft.push(Object.fromEntries(Object.entries(ac).filter(([, value]) => value !== undefined && value !== null)));
    }
    return aircraft;
}

/**
 * A flight plan record in the shape of a simulator flight plan, for /api/flightplan/hex/:hex and
 * the flight plan panels. phase is the FDPS flight status in lower case (proposed, active, ...).
 * With navdb (the CIFP index from lib/nas-navdb.js) the route is expanded into sid_waypoints,
 * waypoints and star_waypoints with coordinates, and the airports get dep_lat/dep_lon and
 * dst_lat/dst_lon; route_unresolved lists route items the CIFP could not place.
 */
function toSimFlightPlan(record, { navdb = null } = {}) {
    const plan = {
        hex: fdpsHex(record),
        flight: record.callsign,
        registration: record.registration,
        aircraft_type: record.aircraftType,
        type: record.flightRules,
        dep: record.departure,
        dst: record.arrival,
        route: record.route,
        flight_rules: record.flightRules,
        target_alt: record.assignedAltitudeFt ?? record.requestedAltitudeFt,
        requested_alt: record.requestedAltitudeFt,
        requested_speed_kt: record.requestedSpeedKt,
        phase: record.status ? record.status.toLowerCase() : undefined,
        status: record.status,
        departure_time: record.departureTime,
        arrival_time: record.arrivalTime,
        squawk: record.beaconCode,
        centre: record.centre,
        gufi: record.gufi,
        source: 'fdps',
    };
    const position = record.position;
    if (position && Number.isFinite(position.lat) && Number.isFinite(position.lon)) {
        Object.assign(plan, { ac_lat: position.lat, ac_lon: position.lon, ac_gs: position.speedKt, ac_position_time: position.time });
    }
    if (navdb) {
        const expanded = expandNasRoute(record.route, navdb, { departure: record.departure, arrival: record.arrival });
        Object.assign(plan, {
            dep_lat: expanded.dep_lat,
            dep_lon: expanded.dep_lon,
            dst_lat: expanded.dst_lat,
            dst_lon: expanded.dst_lon,
            sid: expanded.sid,
            star: expanded.star,
            sid_waypoints: expanded.sid_waypoints,
            waypoints: expanded.waypoints,
            star_waypoints: expanded.star_waypoints,
            route_unresolved: expanded.unresolved.length ? expanded.unresolved : undefined,
            navdata: navdb.source && navdb.source.cycle ? `FAA CIFP ${navdb.source.cycle}` : 'FAA CIFP',
        });
        if (plan.ac_lat !== undefined) Object.assign(plan, nextFix(plan));
    }
    return Object.fromEntries(Object.entries(plan).filter(([, value]) => value !== undefined && value !== null));
}

/** Distance in nm from (lat, lon) to the leg a-b, on a flat projection around the point. */
function legDistanceNm(lat, lon, a, b) {
    const kx = Math.cos(lat * Math.PI / 180) * 60;
    const dLon = l => ((l - lon + 540) % 360) - 180;
    const ax = dLon(a.lon) * kx;
    const ay = (a.lat - lat) * 60;
    const bx = dLon(b.lon) * kx;
    const by = (b.lat - lat) * 60;
    const dx = bx - ax;
    const dy = by - ay;
    const len2 = dx * dx + dy * dy;
    const t = len2 ? Math.min(1, Math.max(0, -(ax * dx + ay * dy) / len2)) : 0;
    return Math.hypot(ax + t * dx, ay + t * dy);
}

/**
 * The fix the aircraft is headed to, as the simulator reports it: the end of the route leg
 * (departure airport, SID, en route and STAR fixes, destination airport) nearest the aircraft's
 * position. Returns next_fix ({ id, kind: 'waypoint' | 'airport', lat, lon, dist_nm }) and
 * next_wpt_idx / last_wpt_idx as indexes into waypoints (the en route list), or {} with no route.
 */
function nextFix(plan) {
    const sid = plan.sid_waypoints || [];
    const enroute = plan.waypoints || [];
    const all = [...sid, ...enroute, ...(plan.star_waypoints || [])];
    if (!all.length) return {};
    const vertices = [
        ...(plan.dep_lat !== undefined ? [{ id: plan.dep, lat: plan.dep_lat, lon: plan.dep_lon, index: -1 }] : []),
        ...all.map((w, index) => ({ ...w, index })),
        ...(plan.dst_lat !== undefined ? [{ id: plan.dst, lat: plan.dst_lat, lon: plan.dst_lon, index: all.length, airport: true }] : []),
    ];
    let target = vertices[vertices.length - 1];
    if (vertices.length > 1) {
        let bestNm = Infinity;
        for (let s = 0; s < vertices.length - 1; s++) {
            const nm = legDistanceNm(plan.ac_lat, plan.ac_lon, vertices[s], vertices[s + 1]);
            // On a tie (at a fix) the later leg: that fix is reached, the next one is ahead
            if (nm <= bestNm + 1e-6) { bestNm = nm; target = vertices[s + 1]; }
        }
    }
    const next_fix = {
        id: target.id,
        kind: target.airport ? 'airport' : 'waypoint',
        lat: target.lat,
        lon: target.lon,
        dist_nm: Math.round(distanceNm(plan.ac_lat, plan.ac_lon, target.lat, target.lon) * 10) / 10,
    };
    const next = Math.min(Math.max(target.index - sid.length, 0), enroute.length);
    return { next_fix, next_wpt_idx: next, last_wpt_idx: next - 1 };
}

/** The most recently updated flight plan whose dashboard id (see fdpsHex) is hex. */
function findByHex(records, hex) {
    const wanted = String(hex || '').trim().toLowerCase();
    if (!wanted) return null;
    let best = null;
    for (const record of records) {
        if (fdpsHex(record) !== wanted) continue;
        if (!best || timeValue(record.updatedAt) > timeValue(best.updatedAt)) best = record;
    }
    return best;
}

/** The most recently updated flight plan for a callsign, registration, ICAO hex or GUFI. */
function findByIdentifier(records, identifier) {
    return findFlightPlans(records, identifier)[0] || null;
}

/**
 * Reads the relay's flight plan snapshot (re-parsed only when the file changes) and lists the
 * aircraft within radiusNm of the centre (radiusNm 0 or no centre: anywhere) reported in the
 * last maxAgeSec seconds.
 */
function createFdpsLiveSource({ file, lat, lon, radiusNm = 250, maxAgeSec = 60 }) {
    let cache = { mtimeMs: null, size: null, snapshot: null };
    const near = radiusNm > 0 && (lat || lon) ? { lat, lon, radiusNm } : null;

    function snapshot() {
        if (!fs.existsSync(file)) return null;
        const stat = fs.statSync(file);
        if (stat.mtimeMs !== cache.mtimeMs || stat.size !== cache.size) {
            cache = { mtimeMs: stat.mtimeMs, size: stat.size, snapshot: JSON.parse(fs.readFileSync(file, 'utf8')) };
        }
        return cache.snapshot;
    }

    return {
        filters: { near, maxAgeSec },
        read(now = Date.now()) {
            const current = snapshot();
            if (!current) {
                return { now: now / 1000, aircraft: [], unavailable: `no FDPS flight plan snapshot at ${file} yet` };
            }
            return { now: now / 1000, aircraft: toAircraft(current.flights || [], { near, maxAgeSec }, now), generatedAt: current.generatedAt };
        },
    };
}

module.exports = { fdpsHex, toAircraft, toSimFlightPlan, nextFix, findByHex, findByIdentifier, createFdpsLiveSource };
