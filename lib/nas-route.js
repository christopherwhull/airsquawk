/**
 * Expands FAA NAS route text (FDPS agreed.route@nasRouteText) into waypoints with coordinates,
 * using the CIFP index from lib/nas-navdb.js.
 *
 * NAS route text alternates points and the way between them, joined by '.':
 *   KSLC.RUGGD3.PERTY..KAMPR.LONGZ4.KDEN/0058
 *   point  SID  point  direct  point  STAR  point (/HHMM: estimated arrival time)
 * A point is a fix, navaid or airport; a latitude/longitude ('4017N/08512W'); or a fix-radial-
 * distance ('PUB033019': 19 nm out on the PUB 033 radial). Between two points: '' (direct), '/'
 * (route amended from the present position: also direct here), an airway (J98, V7, Q13, T300) or
 * a SID or STAR (RUGGD3, LONGZ4).
 *
 * The result is in the simulator's flight plan shape: sid_waypoints (SID, ending at its
 * transition fix), waypoints (en route) and star_waypoints (STAR, from its transition fix), each
 * a list of { id, lat, lon }. SID and STAR runway transitions are left out: the runway in use is
 * not in the flight plan.
 */

const EARTH_RADIUS_NM = 3440.065;
const toRad = d => d * Math.PI / 180;
const toDeg = r => r * 180 / Math.PI;
const round5 = v => Math.round(v * 1e5) / 1e5;

function distanceNm(lat1, lon1, lat2, lon2) {
    const dLat = toRad(lat2 - lat1);
    const dLon = toRad(lon2 - lon1);
    const a = Math.sin(dLat / 2) ** 2 + Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.sin(dLon / 2) ** 2;
    return 2 * EARTH_RADIUS_NM * Math.asin(Math.min(1, Math.sqrt(a)));
}

/** The point distNm from (lat, lon) on a true bearing. */
function projectNm(lat, lon, bearingDeg, distNm) {
    const d = distNm / EARTH_RADIUS_NM;
    const b = toRad(bearingDeg);
    const p1 = toRad(lat);
    const p2 = Math.asin(Math.sin(p1) * Math.cos(d) + Math.cos(p1) * Math.sin(d) * Math.cos(b));
    const l2 = toRad(lon) + Math.atan2(Math.sin(b) * Math.sin(d) * Math.cos(p1), Math.cos(d) - Math.sin(p1) * Math.sin(p2));
    return [round5(toDeg(p2)), round5(((toDeg(l2) + 540) % 360) - 180)];
}

/** '4017N/08512W', '40N/085W', '401730N/0851200W' or '4017/08512' (north and west assumed). */
function parseLatLon(token) {
    const m = /^(\d{2})(\d{2})?(\d{2})?([NS])?\/?(\d{3})(\d{2})?(\d{2})?([EW])?$/.exec(token);
    if (!m || (!m[4] && !m[8] && !token.includes('/'))) return null;
    const lat = (Number(m[1]) + Number(m[2] || 0) / 60 + Number(m[3] || 0) / 3600) * (m[4] === 'S' ? -1 : 1);
    const lon = (Number(m[5]) + Number(m[6] || 0) / 60 + Number(m[7] || 0) / 3600) * (m[8] === 'E' ? 1 : -1);
    if (Math.abs(lat) > 90 || Math.abs(lon) > 180) return null;
    return [round5(lat), round5(lon)];
}

/** 'PUB033019' -> { base: 'PUB', radial: 33, distanceNm: 19 } */
function parseFixRadialDistance(token) {
    const m = /^([A-Z][A-Z0-9]{1,4})(\d{3})(\d{3})$/.exec(token);
    if (!m || Number(m[2]) > 360) return null;
    return { base: m[1], radial: Number(m[2]), distanceNm: Number(m[3]) };
}

/** The CIFP airport ident for an identifier (FAA identifiers like ORD map to KORD). */
function airportIdent(db, id) {
    if (!id) return null;
    if (db.airports[id]) return id;
    return db.alias && db.alias[id] ? db.alias[id] : null;
}

/** Every place a point token could be: [{ lat, lon, kind, declination? }]. */
function candidates(db, token) {
    const ll = parseLatLon(token);
    if (ll) return [{ lat: ll[0], lon: ll[1], kind: 'latlon' }];
    const named = (db.fixes[token] || []).map(c => ({ lat: c[0], lon: c[1], kind: c[2], declination: c[3] }));
    const airport = airportIdent(db, token);
    if (airport) named.push({ lat: db.airports[airport][0], lon: db.airports[airport][1], kind: 'airport', airport });
    if (named.length) return named;
    const frd = parseFixRadialDistance(token);
    if (frd) {
        return candidates(db, frd.base)
            .filter(base => base.kind !== 'latlon')
            .map(base => {
                const [lat, lon] = projectNm(base.lat, base.lon, frd.radial + (base.declination || 0), frd.distanceNm);
                return { lat, lon, kind: 'frd' };
            });
    }
    return [];
}

const MAX_HOP_NM = 1000;
const PROCEDURE_LIKE = /^[A-Z]{3,6}\d[A-Z]?$/;
const AIRWAY_LIKE = /^[A-Z]{1,2}\d{1,4}[A-Z]?$/;

function nearest(list, lat, lon) {
    let best = null;
    let bestD = Infinity;
    for (const c of list) {
        const d = distanceNm(lat, lon, c.lat, c.lon);
        if (d < bestD) { best = c; bestD = d; }
    }
    return best;
}

/** The airway points strictly between two fixes, in flying order, or null. */
function airwayBetween(db, name, from, to) {
    let best = null;
    for (const segment of db.airways[name] || []) {
        const starts = [];
        const ends = [];
        segment.forEach((p, i) => {
            if (p[0] === from) starts.push(i);
            if (p[0] === to) ends.push(i);
        });
        for (const i of starts) {
            for (const j of ends) {
                if (i === j) continue;
                if (!best || Math.abs(i - j) < Math.abs(best.i - best.j)) best = { segment, i, j };
            }
        }
    }
    if (!best) return null;
    const { segment, i, j } = best;
    const between = i < j ? segment.slice(i + 1, j) : segment.slice(j + 1, i).reverse();
    return { points: between, from: segment[i], to: segment[j] };
}

/** A SID's points from its common route through the transition ending at exitFix. */
function sidPoints(proc, exitFix) {
    const common = proc.c || [];
    if (proc.t && proc.t[exitFix]) return [...common, ...proc.t[exitFix]];
    const inCommon = common.findIndex(p => p[0] === exitFix);
    if (inCommon >= 0) return common.slice(0, inCommon + 1);
    for (const points of Object.values(proc.t || {})) {
        const at = points.findIndex(p => p[0] === exitFix);
        if (at >= 0) return [...common, ...points.slice(0, at + 1)];
    }
    return common;
}

/** A STAR's points from the transition starting at entryFix through its common route. */
function starPoints(proc, entryFix) {
    const common = proc.c || [];
    if (proc.t && proc.t[entryFix]) return [...proc.t[entryFix], ...common];
    const inCommon = common.findIndex(p => p[0] === entryFix);
    if (inCommon >= 0) return common.slice(inCommon);
    for (const points of Object.values(proc.t || {})) {
        const at = points.findIndex(p => p[0] === entryFix);
        if (at >= 0) return [...points.slice(at), ...common];
    }
    return common;
}

/** A point element without what follows a '/' (KDEN/0058: arrival time) or a '*' (KMSP*). */
function pointToken(raw) {
    const clean = String(raw || '').replace(/\*/g, '');
    return parseLatLon(clean) ? clean : clean.split('/')[0];
}

/**
 * A SID or STAR at an airport by its name in the route. Nav databases keep procedure names to 6
 * characters (ARINC 424) by shortening the fix name: a filed RIDAV5C is stored as RIDA5C,
 * MEZCA1A as MEZC1A. The full name is tried first, then that short form.
 */
function procedure(db, kind, airport, name) {
    const byName = airport && db[kind] && db[kind][airport];
    if (!byName || !name) return null;
    if (byName[name]) return byName[name];
    const m = /^([A-Z]+)(\d[A-Z]?)$/.exec(name);
    if (!m || name.length <= 6) return null;
    return byName[m[1].slice(0, 6 - m[2].length) + m[2]] || null;
}

/** Splits route text into point and connector items, keeping points and connectors alternating. */
function tokenize(db, text, depIdent, dstIdent) {
    const elements = String(text || '').toUpperCase().replace(/\s+/g, '').split('.');
    const items = [];
    const isConnector = el => (db.airways[el])
        || procedure(db, 'sids', depIdent, el)
        || procedure(db, 'stars', dstIdent, el)
        || ((PROCEDURE_LIKE.test(el) || AIRWAY_LIKE.test(el)) && !db.fixes[el] && !airportIdent(db, el));
    const point = raw => ({ type: 'point', token: pointToken(raw) });
    let expectPoint = true;
    for (const el of elements) {
        if (expectPoint) {
            if (el === '' || el === '/') continue;
            items.push(point(el));
            expectPoint = false;
        } else if (el === '' || el === '/') {
            items.push({ type: 'connector', token: el, kind: 'direct' });
            expectPoint = true;
        } else if (isConnector(el)) {
            items.push({ type: 'connector', token: el });
            expectPoint = true;
        } else {
            // Two points in a row: direct between them
            items.push({ type: 'connector', token: '', kind: 'direct' });
            items.push(point(el));
        }
    }
    return items.filter(item => item.type !== 'point' || item.token);
}

const SEGMENT_RANK = { enroute: 0, sid: 1, star: 2 };

/**
 * Waypoints for a NAS route. departure and arrival (the flight plan's airports) are used when
 * the route text does not start or end at an airport.
 * Returns { dep, dst, dep_lat, dep_lon, dst_lat, dst_lon, sid, star, sid_waypoints, waypoints,
 * star_waypoints, unresolved } (unresolved: tokens that could not be placed or expanded).
 */
function expandNasRoute(routeText, db, { departure, arrival } = {}) {
    const result = { sid_waypoints: [], waypoints: [], star_waypoints: [], unresolved: [] };
    if (!db) return result;

    const elements = String(routeText || '').toUpperCase().replace(/\s+/g, '').split('.');
    const depIdent = airportIdent(db, pointToken(elements[0])) || airportIdent(db, pointToken(String(departure || '').toUpperCase()));
    const dstIdent = airportIdent(db, pointToken(elements[elements.length - 1])) || airportIdent(db, pointToken(String(arrival || '').toUpperCase()));
    if (depIdent) Object.assign(result, { dep: depIdent, dep_lat: db.airports[depIdent][0], dep_lon: db.airports[depIdent][1] });
    if (dstIdent) Object.assign(result, { dst: dstIdent, dst_lat: db.airports[dstIdent][0], dst_lon: db.airports[dstIdent][1] });
    if (!routeText) return result;

    const items = tokenize(db, routeText, depIdent, dstIdent);
    const points = items.filter(item => item.type === 'point');
    for (const p of points) p.candidates = candidates(db, p.token);

    // The route's first and last points are the airports when they name them.
    const firstPoint = points[0];
    const lastPoint = points[points.length - 1];
    if (firstPoint && depIdent && airportIdent(db, firstPoint.token) === depIdent) firstPoint.airportEnd = 'dep';
    if (lastPoint && lastPoint !== firstPoint && dstIdent && airportIdent(db, lastPoint.token) === dstIdent) lastPoint.airportEnd = 'dst';
    for (const p of points) {
        if (p.airportEnd) p.chosen = p.candidates.find(c => c.kind === 'airport') || p.candidates[0];
        else if (p.candidates.length === 1) p.chosen = p.candidates[0];
    }

    // Classify connectors, and let airways and procedures place the points they join.
    items.forEach((item, i) => {
        if (item.type !== 'connector' || item.kind) return;
        const prev = items[i - 1];
        const next = items[i + 1];
        const sid = procedure(db, 'sids', depIdent, item.token);
        const star = procedure(db, 'stars', dstIdent, item.token);
        if (sid && (!prev || prev.airportEnd === 'dep' || !star)) {
            item.kind = 'sid';
            item.points = sidPoints(sid, next && next.token);
            result.sid = item.token;
        } else if (star) {
            item.kind = 'star';
            item.points = starPoints(star, prev && prev.token);
            result.star = item.token;
        } else if (db.airways[item.token] && prev && next) {
            const along = airwayBetween(db, item.token, prev.token, next.token);
            if (along) {
                item.kind = 'airway';
                item.points = along.points;
                // Both ends are on the airway: these are the fixes the route means
                prev.chosen = { lat: along.from[1], lon: along.from[2], kind: 'airway' };
                next.chosen = { lat: along.to[1], lon: along.to[2], kind: 'airway' };
                prev.trusted = true;
                next.trusted = true;
            }
        }
        if (!item.kind) {
            item.kind = 'direct';
            result.unresolved.push(item.token);
        }
        if (item.points && item.points.length) {
            const placed = (p, fix) => p && !p.chosen && fix && p.token === fix[0]
                && (p.candidates.find(c => Math.abs(c.lat - fix[1]) < 0.01 && Math.abs(c.lon - fix[2]) < 0.01)
                    || { lat: fix[1], lon: fix[2], kind: 'procedure' });
            const last = item.points[item.points.length - 1];
            const head = item.points[0];
            if (item.kind === 'sid' && next && next.token === last[0]) {
                next.chosen = next.chosen || placed(next, last) || undefined;
                next.trusted = true;
            }
            if (item.kind === 'star' && prev && prev.token === head[0]) {
                prev.chosen = prev.chosen || placed(prev, head) || undefined;
                prev.trusted = true;
            }
        }
    });

    // Remaining ambiguous names: the candidate nearest the previous placed point, else the next.
    points.forEach((p, i) => {
        if (p.chosen || !p.candidates.length) return;
        const before = points.slice(0, i).reverse().find(q => q.chosen);
        const after = points.slice(i + 1).find(q => q.chosen);
        const anchor = before ? before.chosen
            : after ? after.chosen
                : depIdent ? { lat: result.dep_lat, lon: result.dep_lon }
                    : dstIdent ? { lat: result.dst_lat, lon: result.dst_lon } : null;
        p.chosen = anchor ? nearest(p.candidates, anchor.lat, anchor.lon) : p.candidates[0];
    });

    // The CIFP covers the US, so a foreign fix sharing a US fix's name (navaid idents repeat
    // across countries) would land far away. Such names come after the route has left the CIFP:
    // after a point it does not have, or after an oceanic latitude/longitude point. A looked-up
    // point there is dropped when it is more than MAX_HOP_NM from the last point kept (with none
    // kept yet, from the next one). Other points are left alone: amended routes carry long directs
    // from the present position ('KORD./.BLD108020..ANJLL'), and the last US fix before a foreign
    // leg ('JHW106036..PSX.J177.TAM') can be far from the fix before it. Latitude/longitude
    // points, the route's airports and fixes confirmed by an airway or procedure are kept.
    let previous = null;
    let previousPoint = null;
    items.forEach((item, i) => {
        if (item.type === 'connector') {
            if (item.token === '/') { previous = null; previousPoint = null; }
            return;
        }
        const p = item;
        if (p.chosen && !p.trusted && !p.airportEnd && p.chosen.kind !== 'latlon') {
            const afterUnknown = previousPoint && !previousPoint.chosen;
            const afterOceanic = previous && previous.kind === 'latlon';
            if (afterUnknown || afterOceanic) {
                const next = items.slice(i + 1).find(q => q.type === 'point' && q.chosen);
                const anchor = previous || (next && next.chosen);
                if (anchor && distanceNm(p.chosen.lat, p.chosen.lon, anchor.lat, anchor.lon) > MAX_HOP_NM) p.chosen = null;
            }
        }
        if (p.chosen) previous = p.chosen;
        previousPoint = p;
    });

    // Lay the route out, merging a fix listed twice in a row (a procedure's transition fix).
    const sequence = [];
    const push = (id, lat, lon, segment) => {
        const prev = sequence[sequence.length - 1];
        if (prev && prev.id === id && Math.abs(prev.lat - lat) < 0.02 && Math.abs(prev.lon - lon) < 0.02) {
            if (SEGMENT_RANK[segment] > SEGMENT_RANK[prev.segment]) prev.segment = segment;
            return;
        }
        sequence.push({ id, lat: round5(lat), lon: round5(lon), segment });
    };
    for (const item of items) {
        if (item.type === 'point') {
            if (item.airportEnd) continue;
            if (!item.chosen) { result.unresolved.push(item.token); continue; }
            push(item.token, item.chosen.lat, item.chosen.lon, 'enroute');
        } else if (item.points) {
            const segment = item.kind === 'airway' ? 'enroute' : item.kind;
            for (const [id, lat, lon] of item.points) push(id, lat, lon, segment);
        }
    }
    for (const w of sequence) {
        const list = w.segment === 'sid' ? result.sid_waypoints : w.segment === 'star' ? result.star_waypoints : result.waypoints;
        list.push({ id: w.id, lat: w.lat, lon: w.lon });
    }
    return result;
}

module.exports = { expandNasRoute, parseLatLon, parseFixRadialDistance, projectNm, distanceNm, airwayBetween, sidPoints, starPoints };
