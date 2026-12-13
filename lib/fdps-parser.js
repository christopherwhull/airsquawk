const { XMLParser } = require('fast-xml-parser');

const parser = new XMLParser({
    ignoreAttributes: false,
    ignoreDeclaration: true,
    attributeNamePrefix: '@_',
    removeNSPrefix: true,
    trimValues: true,
    // Keep element text as strings: codes such as beacon codes (0420) and computer ids (017)
    // lose their leading zeros as numbers.
    parseTagValue: false,
    parseAttributeValue: false,
    allowBooleanAttributes: true,
});

const NAMED_FIELDS = [
    'flight', 'callsign', 'identifier', 'icao', 'icaoAddress', 'aircraftAddress', 'registration',
    'flightIdentifier', 'origin', 'destination', 'dep', 'dst', 'route', 'routeText', 'sid', 'star',
    'altitude', 'assignedAltitude', 'requestedAltitude', 'phase', 'status',
];

function isObject(value) {
    return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function walk(value, callback, path = '') {
    if (Array.isArray(value)) {
        value.forEach((item, index) => walk(item, callback, `${path}[${index}]`));
        return;
    }
    if (!isObject(value)) return;

    for (const [key, child] of Object.entries(value)) {
        const nextPath = path ? `${path}.${key}` : key;
        callback(key, child, nextPath);
        walk(child, callback, nextPath);
    }
}

function asArray(value) {
    if (value === undefined || value === null) return [];
    return Array.isArray(value) ? value : [value];
}

function textValue(value) {
    if (typeof value === 'string' || typeof value === 'number') return String(value);
    if (isObject(value) && (typeof value['#text'] === 'string' || typeof value['#text'] === 'number')) {
        return String(value['#text']);
    }
    return null;
}

function normalizedKey(key) {
    return String(key).replace(/[^a-zA-Z0-9]/g, '').toLowerCase();
}

function collectNamedValues(root, names) {
    const wanted = new Set(names.map(normalizedKey));
    const values = {};

    walk(root, (key, child) => {
        const normalized = normalizedKey(key);
        if (!wanted.has(normalized)) return;

        for (const item of asArray(child)) {
            const text = textValue(item);
            if (text) {
                const target = names.find(name => normalizedKey(name) === normalized);
                if (target) {
                    values[target] = values[target] || [];
                    if (!values[target].includes(text)) values[target].push(text);
                    if (normalized === normalizedKey('flightIdentifier')) {
                        values.identifier = values.identifier || [];
                        if (!values.identifier.includes(text)) values.identifier.push(text);
                    }
                    if (normalized === normalizedKey('routeText') || normalized === normalizedKey('route')) {
                        values.route = values.route || [];
                        if (!values.route.includes(text)) values.route.push(text);
                    }
                    if (normalized === normalizedKey('aircraftAddress') || normalized === normalizedKey('icaoAddress')) {
                        values.icao = values.icao || [];
                        if (!values.icao.includes(text)) values.icao.push(text);
                        values.icaoAddress = values.icaoAddress || [];
                        if (!values.icaoAddress.includes(text)) values.icaoAddress.push(text);
                    }
                }
            }
        }
    });

    return values;
}

// --- FIXM flights (SFDPS FlightFIXM messages) ---

function attr(node, name) {
    if (!isObject(node)) return null;
    const value = node[`@_${name}`];
    return value === undefined || value === null || value === '' ? null : String(value);
}

function numberValue(node) {
    const text = textValue(node);
    if (text === null || text === '') return null;
    const number = Number(text);
    return Number.isFinite(number) ? number : null;
}

function first(...values) {
    for (const value of values) {
        if (value !== undefined && value !== null) return value;
    }
    return null;
}

// Drops null, undefined and empty-object values so records only carry what a message said.
function compact(object) {
    const out = {};
    for (const [key, value] of Object.entries(object)) {
        if (value === null || value === undefined) continue;
        if (isObject(value)) {
            const inner = compact(value);
            if (Object.keys(inner).length) out[key] = inner;
        } else {
            out[key] = value;
        }
    }
    return out;
}

function runwayTimes(point) {
    const runwayTime = point?.runwayPositionAndTime?.runwayTime;
    return {
        actual: attr(runwayTime?.actual, 'time'),
        estimated: attr(runwayTime?.estimated, 'time'),
    };
}

// <assignedAltitude> holds <simple>, <vfr/> or <vfrPlus> (feet); block altitudes are not read.
function altitude(node) {
    if (!isObject(node)) return { feet: null, vfr: null };
    const vfr = node.vfr !== undefined || node.vfrPlus !== undefined ? true : null;
    return { feet: first(numberValue(node.simple), numberValue(node.vfrPlus)), vfr };
}

function position(enRoute) {
    const report = enRoute?.position;
    if (!isObject(report)) return null;
    const pos = textValue(report.position?.location?.pos);
    const [lat, lon] = pos ? pos.trim().split(/\s+/).map(Number) : [];
    if (!Number.isFinite(lat) || !Number.isFinite(lon)) return null;
    // trackVelocity x is the east and y the north component, in knots.
    const east = numberValue(report.trackVelocity?.x);
    const north = numberValue(report.trackVelocity?.y);
    const trackDeg = east !== null && north !== null && (east !== 0 || north !== 0)
        ? Math.round((Math.atan2(east, north) * 180 / Math.PI + 360) % 360) % 360
        : null;
    return compact({
        lat,
        lon,
        altitudeFt: numberValue(report.altitude),
        speedKt: numberValue(report.actualSpeed?.surveillance),
        trackDeg,
        time: attr(report, 'positionTime'),
        source: attr(report, 'reportSource'),
    });
}

/**
 * Turns one FIXM <flight> element (parsed by fast-xml-parser with the '@_' attribute prefix and
 * namespace prefixes removed) into a flat record. Only fields present in the message are set.
 */
function normalizeFlight(flight) {
    const identification = flight.flightIdentification;
    const description = flight.aircraftDescription;
    const route = first(flight.agreed?.route, flight.filed?.route, isObject(flight.route) ? flight.route : null);
    const requested = altitude(flight.requestedAltitude);
    const assigned = altitude(flight.assignedAltitude);
    const departureTimes = runwayTimes(flight.departure);
    const arrivalTimes = runwayTimes(flight.arrival);

    return compact({
        gufi: textValue(flight.gufi),
        callsign: attr(identification, 'aircraftIdentification'),
        computerId: attr(identification, 'computerId'),
        flightPlanId: attr(flight.flightPlan, 'identifier'),
        source: attr(flight, 'source'),
        timestamp: attr(flight, 'timestamp'),
        centre: attr(flight, 'centre'),
        flightType: attr(flight, 'flightType'),
        status: attr(flight.flightStatus, 'fdpsFlightStatus'),
        operator: attr(flight.operator?.operatingOrganization?.organization, 'name'),
        departure: attr(flight.departure, 'departurePoint'),
        arrival: attr(flight.arrival, 'arrivalPoint'),
        departureTime: departureTimes,
        arrivalTime: arrivalTimes,
        flightRules: attr(route, 'initialFlightRules'),
        route: attr(route, 'nasRouteText'),
        aircraftType: textValue(description?.aircraftType?.icaoModelIdentifier),
        aircraftAddress: attr(description, 'aircraftAddress'),
        registration: attr(description, 'registration'),
        wakeTurbulence: attr(description, 'wakeTurbulence'),
        equipmentQualifier: attr(description, 'equipmentQualifier'),
        requestedAltitudeFt: requested.feet,
        assignedAltitudeFt: assigned.feet,
        assignedVfr: assigned.vfr,
        requestedSpeedKt: numberValue(flight.requestedAirspeed?.nasAirspeed),
        beaconCode: textValue(flight.enRoute?.beaconCodeAssignment?.currentBeaconCode),
        remarks: attr(flight.flightPlan, 'flightPlanRemarks'),
        controllingUnit: attr(flight.controllingUnit, 'unitIdentifier'),
        controllingSector: attr(flight.controllingUnit, 'sectorIdentifier'),
        position: position(flight.enRoute),
    });
}

function looksLikeFlight(node) {
    return isObject(node) && (node.gufi !== undefined || node.flightIdentification !== undefined);
}

// Every FIXM flight in a parsed document. SFDPS wraps them as MessageCollection/message/flight,
// and batch messages (BATCH_TH_FIXM) carry many.
function extractFlights(data) {
    const flights = [];
    const visit = node => {
        if (Array.isArray(node)) { node.forEach(visit); return; }
        if (!isObject(node)) return;
        for (const [key, child] of Object.entries(node)) {
            if (key.startsWith('@_') || key === '#text') continue;
            if (key === 'flight') {
                for (const item of asArray(child)) {
                    if (looksLikeFlight(item)) flights.push(normalizeFlight(item));
                    else visit(item);
                }
            } else {
                visit(child);
            }
        }
    };
    visit(data);
    return flights;
}

function parseFdpsPayload(payload) {
    const text = Buffer.isBuffer(payload) ? payload.toString('utf8') : String(payload || '');
    const trimmed = text.trim();

    if (!trimmed) {
        return { format: 'empty', rootName: null, data: null, fields: {}, flights: [], identifiers: [] };
    }

    if (trimmed.startsWith('{') || trimmed.startsWith('[')) {
        try {
            const data = JSON.parse(trimmed);
            const fields = collectNamedValues(data, NAMED_FIELDS);
            return { format: 'json', rootName: null, data, fields, flights: [], identifiers: buildIdentifiers(fields) };
        } catch (_) {
            return { format: 'text', rootName: null, data: null, fields: {}, flights: [], identifiers: [] };
        }
    }

    if (!trimmed.startsWith('<')) {
        return { format: 'text', rootName: null, data: null, fields: {}, flights: [], identifiers: [] };
    }

    try {
        const data = parser.parse(trimmed);
        const rootName = isObject(data) ? Object.keys(data)[0] || null : null;
        const fields = collectNamedValues(data, NAMED_FIELDS);
        const flights = extractFlights(data);
        return { format: 'xml', rootName, data, fields, flights, identifiers: buildIdentifiers(fields, flights) };
    } catch (error) {
        return {
            format: 'xml',
            rootName: null,
            data: null,
            fields: {},
            flights: [],
            identifiers: [],
            parseError: error.message,
        };
    }
}

function buildIdentifiers(fields, flights = []) {
    const identifiers = new Set();
    for (const names of [
        fields.callsign,
        fields.flight,
        fields.identifier,
        fields.icao,
        fields.icaoAddress,
        fields.registration,
    ]) {
        for (const value of asArray(names)) {
            if (value) identifiers.add(String(value).trim());
        }
    }
    for (const flight of flights) {
        for (const value of [flight.callsign, flight.aircraftAddress, flight.registration, flight.flightPlanId]) {
            if (value) identifiers.add(String(value).trim());
        }
    }
    return [...identifiers];
}

module.exports = { parseFdpsPayload, buildIdentifiers, collectNamedValues, extractFlights, normalizeFlight };
