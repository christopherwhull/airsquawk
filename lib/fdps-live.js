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

const LEVEL_FPM = 300;       // |vertical rate| below this is level flight
const CRUISE_MARGIN_FT = 1000;
const APPROACH_NM = 40;
const APPROACH_BELOW_FT = 10000;
const DESCENT_NM = 200;      // below the target level with no rate known: descending this close in

/**
 * A flight phase in the simulator's terms, calculated from FDPS data (FDPS sends none):
 * cancelled / landed / dropped / proposed from the flight status and runway times, then for an
 * airborne flight approach, climb, descend or cruise from altitude, vertical rate (fpm, from
 * successive position reports), the assigned (or requested) altitude and the distance to the
 * destination (nm). Returns null when there is nothing to go on.
 */
function fdpsPhase({ status, departureTime, arrivalTime, altitudeFt, verticalRateFpm, assignedAltitudeFt, requestedAltitudeFt, distToDestNm } = {}) {
    const s = String(status || '').toUpperCase();
    if (s === 'CANCELLED') return 'cancelled';
    if (s === 'COMPLETED' || (arrivalTime && arrivalTime.actual)) return 'landed';
    if (s === 'DROPPED') return 'dropped';
    if (!Number.isFinite(altitudeFt)) {
        if (s === 'PROPOSED' || (departureTime && !departureTime.actual)) return 'proposed';
        return s ? s.toLowerCase() : null;
    }
    const rate = Number.isFinite(verticalRateFpm) ? verticalRateFpm : null;
    const dist = Number.isFinite(distToDestNm) ? distToDestNm : null;
    if (dist !== null && dist < APPROACH_NM && altitudeFt < APPROACH_BELOW_FT && (rate === null || rate <= LEVEL_FPM)) return 'approach';
    if (rate !== null && rate > LEVEL_FPM) return 'climb';
    if (rate !== null && rate < -LEVEL_FPM) return 'descend';
    const target = Number.isFinite(assignedAltitudeFt) ? assignedAltitudeFt : requestedAltitudeFt;
    if (!Number.isFinite(target) || altitudeFt >= target - CRUISE_MARGIN_FT) return 'cruise';
    if (rate !== null) return 'cruise'; // level below the filed level: held there
    return dist !== null && dist < DESCENT_NM ? 'descend' : 'climb';
}

/**
 * Vertical rates from successive position reports: remembers each flight's last report and
 * returns { rateFpm(key, position) }, the rate between the last two reports with different times
 * (null until there are two). Reports more than maxGapSec apart give no rate.
 */
function createVerticalRates({ maxGapSec = 180 } = {}) {
    const last = new Map(); // key -> { t, alt, rate }
    return {
        rateFpm(key, position) {
            const t = Date.parse(position.time);
            const alt = position.altitudeFt;
            if (!key || !Number.isFinite(t) || !Number.isFinite(alt)) return null;
            const previous = last.get(key);
            if (previous && previous.t === t) return previous.rate;
            let rate = null;
            if (previous && t > previous.t && (t - previous.t) / 1000 <= maxGapSec) {
                rate = Math.round((alt - previous.alt) / ((t - previous.t) / 60000));
            }
            if (!previous || t > previous.t) last.set(key, { t, alt, rate });
            return rate;
        },
        prune(keep) { for (const key of last.keys()) if (!keep.has(key)) last.delete(key); },
    };
}

/** An airport's [lat, lon] from the CIFP index (ICAO ident or FAA id), or null. */
function navdbAirport(navdb, code) {
    if (!navdb || !code) return null;
    const id = String(code).toUpperCase();
    return (navdb.airports && (navdb.airports[id] || (navdb.alias && navdb.airports[navdb.alias[id]]))) || null;
}

/**
 * Aircraft with a fresh position, filtered like currentPositions ({ near, bbox, maxAgeSec }),
 * in aircraft.json form. Extra FDPS details ride along under `fdps`. options.rates (from
 * createVerticalRates) adds baro_rate; options.navdb gives the distance to the destination for
 * the calculated phase.
 */
function toAircraft(records, filters = {}, now = Date.now(), { rates = null, navdb = null } = {}) {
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
        const verticalRate = rates ? rates.rateFpm(record.gufi || hex, position) : null;
        const dest = navdbAirport(navdb, record.arrival);
        const phase = fdpsPhase({
            status: record.status,
            departureTime: record.departureTime,
            arrivalTime: record.arrivalTime,
            altitudeFt: position.altitudeFt,
            verticalRateFpm: verticalRate,
            assignedAltitudeFt: record.assignedAltitudeFt,
            requestedAltitudeFt: record.requestedAltitudeFt,
            distToDestNm: dest ? distanceNm(position.lat, position.lon, dest[0], dest[1]) : null,
        });
        const ac = {
            hex,
            type: 'fdps',
            flight: record.callsign || '',
            lat: position.lat,
            lon: position.lon,
            alt_baro: position.altitudeFt,
            gs: position.speedKt,
            track: position.trackDeg,
            baro_rate: verticalRate,
            phase,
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
 * the flight plan panels. phase is calculated (fdpsPhase: climb, cruise, descend, approach,
 * landed, proposed, dropped, cancelled), with verticalRateFpm from the tracked aircraft when
 * known; status keeps the FDPS flight status. With navdb (the CIFP index from lib/nas-navdb.js) the route is expanded into sid_waypoints,
 * waypoints and star_waypoints with coordinates, and the airports get dep_lat/dep_lon and
 * dst_lat/dst_lon; route_unresolved lists route items the CIFP could not place.
 */
function toSimFlightPlan(record, { navdb = null, verticalRateFpm = null } = {}) {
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
        phase: undefined, // set below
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
            navdata: (navdb.source && navdb.source.kind === 'littlenavmap' ? 'MSFS (Little Navmap)'
                : navdb.source && navdb.source.cycle ? `FAA CIFP ${navdb.source.cycle}` : 'FAA CIFP')
                + (navdb.world ? ' + MSFS world data (Little Navmap)' : ''),
        });
        if (plan.ac_lat !== undefined) Object.assign(plan, nextFix(plan));
    }
    const dest = Number.isFinite(plan.dst_lat) ? [plan.dst_lat, plan.dst_lon] : navdbAirport(navdb, record.arrival);
    plan.phase = fdpsPhase({
        status: record.status,
        departureTime: record.departureTime,
        arrivalTime: record.arrivalTime,
        altitudeFt: position ? position.altitudeFt : null,
        verticalRateFpm,
        assignedAltitudeFt: record.assignedAltitudeFt,
        requestedAltitudeFt: record.requestedAltitudeFt,
        distToDestNm: dest && position && Number.isFinite(position.lat)
            ? distanceNm(position.lat, position.lon, dest[0], dest[1]) : null,
    }) || undefined;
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
function createFdpsLiveSource({ file, lat, lon, radiusNm = 250, maxAgeSec = 60, navdb = null }) {
    let cache = { mtimeMs: null, size: null, snapshot: null };
    const rates = createVerticalRates();
    let lastPruned = null;
    // navdb: the CIFP index, or a loader with get() (for the destination distance in the phase)
    const currentNavdb = () => (navdb && typeof navdb.get === 'function' ? navdb.get() : navdb);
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
            const flights = current.flights || [];
            if (current !== lastPruned) { // once per new snapshot: forget flights it no longer holds
                lastPruned = current;
                rates.prune(new Set(flights.map(r => r.gufi).filter(Boolean)));
            }
            const aircraft = toAircraft(flights, { near, maxAgeSec }, now, { rates, navdb: currentNavdb() });
            return { now: now / 1000, aircraft, generatedAt: current.generatedAt };
        },
    };
}

module.exports = {
    fdpsHex, fdpsPhase, createVerticalRates, toAircraft, toSimFlightPlan, nextFix, findByHex, findByIdentifier, createFdpsLiveSource,
};
