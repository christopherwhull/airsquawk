/**
 * Current FAA FDPS flight plans, merged from FIXM flight records (lib/fdps-parser.js normalizeFlight).
 *
 * FDPS sends the full plan (route, aircraft type, requested altitude) only in flight plan (FH) and
 * amendment (AH) messages; track, handoff and other messages repeat the callsign, airports and
 * status and add positions. Records are merged per GUFI so later messages keep the plan.
 */

const HOUR = 60 * 60 * 1000;

// fdpsFlightStatus values after which a flight will not be updated again.
const FINISHED_STATUSES = new Set(['CANCELLED', 'COMPLETED', 'DROPPED']);

// Merged as objects rather than replaced, so an estimate does not wipe an earlier actual time.
const MERGED_OBJECTS = new Set(['departureTime', 'arrivalTime']);

function timeValue(iso) {
    const value = iso ? Date.parse(iso) : NaN;
    return Number.isFinite(value) ? value : null;
}

function normalizeIdentifier(value) {
    return String(value || '').trim().toUpperCase().replace(/\s+/g, '');
}

function flightKey(flight) {
    if (flight.gufi) return flight.gufi;
    if (flight.flightPlanId) return `fp:${flight.flightPlanId}`;
    return null;
}

class FlightPlanStore {
    constructor({ maxAgeMs = 12 * HOUR, finishedAgeMs = HOUR } = {}) {
        this.maxAgeMs = maxAgeMs;
        this.finishedAgeMs = finishedAgeMs;
        this.flights = new Map();
    }

    get size() {
        return this.flights.size;
    }

    /**
     * Merges one flight record. Fields from a message newer than the last one applied replace the
     * stored values; fields from an older message (FDPS delivery is not strictly ordered) only fill
     * gaps. Returns the merged record, or null when the record has no GUFI or flight plan id.
     */
    update(flight, receivedAt = new Date().toISOString()) {
        const key = flightKey(flight);
        if (!key) return null;

        let record = this.flights.get(key);
        if (!record) {
            record = { key, firstSeen: receivedAt, messageCount: 0, messageTypes: [] };
            this.flights.set(key, record);
        }

        const incoming = timeValue(flight.timestamp);
        const stored = timeValue(record.timestamp);
        const newer = incoming === null || stored === null || incoming >= stored;

        for (const [field, value] of Object.entries(flight)) {
            if (value === null || value === undefined || field === 'source') continue;
            if (field === 'timestamp') {
                if (newer) record.timestamp = value;
            } else if (field === 'position') {
                const current = record.position ? timeValue(record.position.time) : null;
                const next = timeValue(value.time);
                if (current === null || next === null || next >= current) record.position = value;
            } else if (MERGED_OBJECTS.has(field)) {
                record[field] = newer ? { ...record[field], ...value } : { ...value, ...record[field] };
            } else if (newer || record[field] === undefined) {
                record[field] = value;
            }
        }

        if (flight.source) {
            if (!record.messageTypes.includes(flight.source)) record.messageTypes.push(flight.source);
            if (newer) record.lastMessageType = flight.source;
            if (flight.route) record.planSource = flight.source;
        }
        record.messageCount++;
        record.updatedAt = receivedAt;
        return record;
    }

    find(identifier) {
        return findFlightPlans(this.flights.values(), identifier);
    }

    /** Removes flights not updated within maxAgeMs, and finished flights after finishedAgeMs. */
    prune(now = Date.now()) {
        let removed = 0;
        for (const [key, record] of this.flights) {
            const updated = timeValue(record.updatedAt) ?? 0;
            const age = now - updated;
            if (age > this.maxAgeMs || (FINISHED_STATUSES.has(record.status) && age > this.finishedAgeMs)) {
                this.flights.delete(key);
                removed++;
            }
        }
        return removed;
    }

    snapshot() {
        return {
            provider: 'faa-fdps',
            generatedAt: new Date().toISOString(),
            count: this.flights.size,
            flights: [...this.flights.values()],
        };
    }

    load(snapshot, now = Date.now()) {
        if (!snapshot || !Array.isArray(snapshot.flights)) return 0;
        for (const record of snapshot.flights) {
            if (record && record.key) this.flights.set(record.key, record);
        }
        this.prune(now);
        return this.flights.size;
    }
}

function sortNewestFirst(records) {
    return records.sort((a, b) => (timeValue(b.updatedAt) ?? 0) - (timeValue(a.updatedAt) ?? 0));
}

/**
 * Flights whose callsign, ICAO address, registration, GUFI or flight plan id matches, newest
 * first. Case and spaces are ignored, so an ADS-B hex such as a6893e matches A6893E.
 */
function findFlightPlans(records, identifier) {
    const wanted = normalizeIdentifier(identifier);
    if (!wanted) return [];
    const matches = [];
    for (const record of records) {
        const values = [record.callsign, record.aircraftAddress, record.registration, record.gufi, record.flightPlanId];
        if (values.some(value => value && normalizeIdentifier(value) === wanted)) matches.push(record);
    }
    return sortNewestFirst(matches);
}

/**
 * Filters snapshot records for the list API. Airports, status and callsign prefix are matched
 * case-insensitively; withRoute keeps only flights whose plan has a route.
 */
function filterFlightPlans(flights, { dep, arr, status, callsign, withRoute } = {}) {
    const upper = value => (value ? String(value).trim().toUpperCase() : null);
    const wantDep = upper(dep);
    const wantArr = upper(arr);
    const wantStatus = upper(status);
    const wantCallsign = upper(callsign);
    return sortNewestFirst(flights.filter(record =>
        (!wantDep || upper(record.departure) === wantDep) &&
        (!wantArr || upper(record.arrival) === wantArr) &&
        (!wantStatus || upper(record.status) === wantStatus) &&
        (!wantCallsign || (upper(record.callsign) || '').startsWith(wantCallsign)) &&
        (!withRoute || Boolean(record.route))
    ));
}

module.exports = { FlightPlanStore, findFlightPlans, filterFlightPlans, normalizeIdentifier, FINISHED_STATUSES };
