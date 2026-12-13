const fs = require('fs');
const os = require('os');
const path = require('path');
const {
    fdpsHex, fdpsPhase, createVerticalRates, toAircraft, toSimFlightPlan, findByHex, findByIdentifier, createFdpsLiveSource,
} = require('../lib/fdps-live');
const { fixtureNavDb } = require('./helpers/cifp-fixture');

const NOW = Date.parse('2026-12-13T06:10:00Z');
const ago = seconds => new Date(NOW - seconds * 1000).toISOString();

const records = [
    {
        key: '861ef38e-a39a-49a3-8f16-5d486fea8aab', gufi: '861ef38e-a39a-49a3-8f16-5d486fea8aab',
        callsign: 'AAY4752', aircraftAddress: 'A2EC1E', registration: 'N123NV', aircraftType: 'A320',
        departure: 'KBTM', arrival: 'KSDF', status: 'ACTIVE', centre: 'ZID', beaconCode: '4521',
        route: 'KBTM..KSDF', assignedAltitudeFt: 33000, requestedAltitudeFt: 35000, updatedAt: ago(5),
        position: { lat: 39.57, lon: -88.06, altitudeFt: 33000, speedKt: 493, trackDeg: 121, time: ago(7) },
    },
    {
        key: '6bc1dbe6-94cd-4c46-83b5-e4f2a9dd5b6c', gufi: '6bc1dbe6-94cd-4c46-83b5-e4f2a9dd5b6c',
        callsign: 'AAL1147', departure: 'KMIA', arrival: 'KIND', status: 'ACTIVE', updatedAt: ago(9),
        position: { lat: 39.76, lon: -86.22, altitudeFt: 2000, speedKt: 121, trackDeg: 225, time: ago(9) },
    },
    {
        key: 'ffff0000-0000-0000-0000-000000000000', gufi: 'ffff0000-0000-0000-0000-000000000000',
        callsign: 'SWA1', status: 'ACTIVE', updatedAt: ago(5),
        position: { lat: 33.9, lon: -118.4, time: ago(5) },
    },
    {
        key: 'old', gufi: 'aaaa1111-0000-0000-0000-000000000000', callsign: 'OLD1', updatedAt: ago(600),
        position: { lat: 41.9, lon: -87.9, time: ago(600) },
    },
];

describe('fdpsHex', () => {
    test('uses the ICAO address in lower case', () => {
        expect(fdpsHex(records[0])).toBe('a2ec1e');
    });

    test('falls back to ~ and the first six GUFI digits', () => {
        expect(fdpsHex(records[1])).toBe('~6bc1db');
        expect(fdpsHex({ aircraftAddress: 'not-hex', gufi: 'ABCDEF12-3456' })).toBe('~abcdef');
        expect(fdpsHex({})).toBeNull();
    });
});

describe('calculated flight phase', () => {
    const airborne = { status: 'ACTIVE', departureTime: { actual: ago(1800) }, assignedAltitudeFt: 35000 };

    test('flight states from the status and runway times', () => {
        expect(fdpsPhase({ status: 'CANCELLED' })).toBe('cancelled');
        expect(fdpsPhase({ status: 'COMPLETED', altitudeFt: 0 })).toBe('landed');
        expect(fdpsPhase({ status: 'ACTIVE', arrivalTime: { actual: ago(60) } })).toBe('landed');
        expect(fdpsPhase({ status: 'DROPPED', altitudeFt: 30000 })).toBe('dropped');
        expect(fdpsPhase({ status: 'PROPOSED' })).toBe('proposed');
        expect(fdpsPhase({ status: 'ACTIVE', departureTime: { estimated: ago(-600) } })).toBe('proposed');
        expect(fdpsPhase({})).toBeNull();
    });

    test('airborne: climb, cruise, descend and approach', () => {
        expect(fdpsPhase({ ...airborne, altitudeFt: 20000, verticalRateFpm: 2000 })).toBe('climb');
        expect(fdpsPhase({ ...airborne, altitudeFt: 34500, verticalRateFpm: 0 })).toBe('cruise');
        expect(fdpsPhase({ ...airborne, altitudeFt: 35000 })).toBe('cruise');
        expect(fdpsPhase({ ...airborne, altitudeFt: 30000, verticalRateFpm: -1800, distToDestNm: 300 })).toBe('descend');
        expect(fdpsPhase({ ...airborne, altitudeFt: 4000, verticalRateFpm: -700, distToDestNm: 20 })).toBe('approach');
        // Level below the filed altitude: held there
        expect(fdpsPhase({ ...airborne, altitudeFt: 24000, verticalRateFpm: 100 })).toBe('cruise');
        // No rate yet: below the target level, by distance to the destination
        expect(fdpsPhase({ ...airborne, altitudeFt: 15000, distToDestNm: 500 })).toBe('climb');
        expect(fdpsPhase({ ...airborne, altitudeFt: 15000, distToDestNm: 120 })).toBe('descend');
        expect(fdpsPhase({ status: 'ACTIVE', altitudeFt: 9000, requestedAltitudeFt: 9000 })).toBe('cruise');
    });

    test('vertical rate from successive position reports', () => {
        const rates = createVerticalRates();
        const at = (s, alt) => ({ time: ago(s), altitudeFt: alt });
        expect(rates.rateFpm('f1', at(60, 10000))).toBeNull();
        expect(rates.rateFpm('f1', at(30, 11000))).toBe(2000);
        expect(rates.rateFpm('f1', at(30, 11000))).toBe(2000);   // same report again
        expect(rates.rateFpm('f1', at(0, 11000))).toBe(0);
        expect(rates.rateFpm('f2', at(600, 5000))).toBeNull();
        expect(rates.rateFpm('f2', at(0, 9000))).toBeNull();     // reports too far apart
        rates.prune(new Set(['f2']));
        expect(rates.rateFpm('f1', at(-30, 12000))).toBeNull();  // forgotten
    });

    test('toAircraft adds baro_rate and the phase, with the CIFP destination distance', () => {
        const rates = createVerticalRates();
        const flight = { ...records[0], arrival: 'KBBB', assignedAltitudeFt: 35000,
            position: { ...records[0].position, lat: 42.9, lon: -85.1, altitudeFt: 6000, time: ago(40) } };
        toAircraft([flight], { maxAgeSec: 60 }, NOW, { rates, navdb: fixtureNavDb() });
        const later = { ...flight, position: { ...flight.position, altitudeFt: 5000, time: ago(10) } };
        const [ac] = toAircraft([later], { maxAgeSec: 60 }, NOW, { rates, navdb: fixtureNavDb() });
        expect(ac).toMatchObject({ baro_rate: -2000, phase: 'approach' });
    });

    test('toSimFlightPlan takes the vertical rate it is given', () => {
        const record = { ...records[0], position: { ...records[0].position, altitudeFt: 20000 } };
        expect(toSimFlightPlan(record, { verticalRateFpm: 2500 }).phase).toBe('climb');
        expect(toSimFlightPlan(record, { verticalRateFpm: -2500 }).phase).toBe('descend');
        expect(toSimFlightPlan({ ...records[0], status: 'PROPOSED', position: undefined }).phase).toBe('proposed');
    });
});

describe('toAircraft', () => {
    test('returns fresh positions in aircraft.json form', () => {
        const aircraft = toAircraft(records, { maxAgeSec: 60 }, NOW);
        // Freshest report first; OLD1 (10 minutes old) is left out.
        expect(aircraft.map(a => a.flight)).toEqual(['SWA1', 'AAY4752', 'AAL1147']);
        expect(aircraft[1]).toEqual({
            hex: 'a2ec1e', type: 'fdps', flight: 'AAY4752', lat: 39.57, lon: -88.06,
            alt_baro: 33000, gs: 493, track: 121, phase: 'cruise', squawk: '4521', r: 'N123NV', t: 'A320',
            seen: 7, seen_pos: 7,
            fdps: { gufi: records[0].gufi, departure: 'KBTM', arrival: 'KSDF', status: 'ACTIVE', centre: 'ZID' },
        });
    });

    test('limits to a radius', () => {
        const near = { lat: 41.6106, lon: -86.7225, radiusNm: 250 };
        expect(toAircraft(records, { near, maxAgeSec: 60 }, NOW).map(a => a.hex)).toEqual(['a2ec1e', '~6bc1db']);
    });

    test('keeps only the freshest flight when two share an id', () => {
        const twin = { ...records[1], key: 'twin', callsign: 'AAL1147X', updatedAt: ago(1), position: { ...records[1].position, time: ago(2) } };
        const aircraft = toAircraft([records[1], twin], { maxAgeSec: 60 }, NOW);
        expect(aircraft.map(a => a.flight)).toEqual(['AAL1147X']);
    });
});

describe('flight plans for the dashboard', () => {
    test('toSimFlightPlan uses simulator field names', () => {
        expect(toSimFlightPlan(records[0])).toMatchObject({
            hex: 'a2ec1e', flight: 'AAY4752', dep: 'KBTM', dst: 'KSDF', route: 'KBTM..KSDF',
            target_alt: 33000, requested_alt: 35000, phase: 'cruise', status: 'ACTIVE', aircraft_type: 'A320', source: 'fdps',
        });
        expect(toSimFlightPlan(records[0]).waypoints).toBeUndefined();
    });

    test('toSimFlightPlan with CIFP nav data expands the route into waypoints with coordinates', () => {
        const navdb = fixtureNavDb();
        const plan = toSimFlightPlan({ ...records[0], departure: 'KAAA', arrival: 'KBBB', route: 'KAAA.DEPRT1.BRAVO.J1.CHRLI.ARRVL2.KBBB/0100' }, { navdb });
        expect(plan).toMatchObject({
            dep: 'KAAA', dst: 'KBBB', dep_lat: 40, dep_lon: -90, dst_lat: 43, dst_lon: -85,
            sid: 'DEPRT1', star: 'ARRVL2', navdata: 'FAA CIFP 2612',
        });
        expect(plan.sid_waypoints.map(w => w.id)).toEqual(['ALPHA', 'ABC', 'BRAVO']);
        expect(plan.star_waypoints.map(w => w.id)).toEqual(['CHRLI', 'TERMA', 'DELTA']);
        expect(plan.waypoints).toEqual([]);
        expect(plan.route_unresolved).toBeUndefined();

        const between = toSimFlightPlan({ ...records[0], route: 'KAAA..ALPHA.J1.CHRLI.ARRVL2.KBBB', departure: 'KAAA', arrival: 'KBBB',
            position: { lat: 41.2, lon: -87.6, speedKt: 450, time: ago(5) } }, { navdb });
        expect(between).toMatchObject({ ac_lat: 41.2, ac_lon: -87.6, ac_gs: 450, next_wpt_idx: 2, last_wpt_idx: 1 });
        expect(between.waypoints.map(w => w.id)).toEqual(['ALPHA', 'ABC', 'BRAVO']);
        expect(between.next_fix).toMatchObject({ id: 'BRAVO', kind: 'waypoint', lat: 41.5, lon: -87 });
        expect(between.next_fix.dist_nm).toBeGreaterThan(20);
        const arriving = toSimFlightPlan({ ...records[0], route: 'KAAA..ALPHA.J1.CHRLI.ARRVL2.KBBB', departure: 'KAAA', arrival: 'KBBB',
            position: { lat: 42.9, lon: -85.1, speedKt: 180 } }, { navdb });
        expect(arriving.next_fix).toMatchObject({ id: 'KBBB', kind: 'airport' });
        expect(arriving).toMatchObject({ next_wpt_idx: 3, last_wpt_idx: 2 });

        const foreign = toSimFlightPlan({ ...records[0], departure: 'KAAA', arrival: 'EGLL', route: 'KAAA..ALPHA..FORGN..EGLL' }, { navdb });
        expect(foreign.waypoints).toEqual([{ id: 'ALPHA', lat: 40.5, lon: -89 }]);
        expect(foreign.route_unresolved).toEqual(['FORGN', 'EGLL']);
        expect(foreign.dst_lat).toBeUndefined();
    });

    test('findByHex matches ICAO and ~ ids', () => {
        expect(findByHex(records, 'A2EC1E').callsign).toBe('AAY4752');
        expect(findByHex(records, '~6bc1db').callsign).toBe('AAL1147');
        expect(findByHex(records, 'abcdef')).toBeNull();
    });

    test('findByIdentifier matches callsign and registration', () => {
        expect(findByIdentifier(records, 'aal1147').gufi).toBe(records[1].gufi);
        expect(findByIdentifier(records, 'N123NV').callsign).toBe('AAY4752');
        expect(findByIdentifier(records, 'NOPE')).toBeNull();
    });
});

describe('createFdpsLiveSource', () => {
    let dir;
    beforeEach(() => { dir = fs.mkdtempSync(path.join(os.tmpdir(), 'fdps-live-')); });
    afterEach(() => { fs.rmSync(dir, { recursive: true, force: true }); });

    test('reports unavailable until the snapshot exists, then reads it', () => {
        const file = path.join(dir, 'fdps-flightplans.json');
        const source = createFdpsLiveSource({ file, lat: 41.6106, lon: -86.7225, radiusNm: 250, maxAgeSec: 60 });
        expect(source.read(NOW)).toMatchObject({ aircraft: [], unavailable: expect.stringContaining('no FDPS flight plan snapshot') });

        fs.writeFileSync(file, JSON.stringify({ generatedAt: ago(1), flights: records }));
        const result = source.read(NOW);
        expect(result.unavailable).toBeUndefined();
        expect(result.aircraft.map(a => a.flight)).toEqual(['AAY4752', 'AAL1147']);
    });

    test('radius 0 means the whole feed', () => {
        const source = createFdpsLiveSource({ file: 'unused', lat: 41.6, lon: -86.7, radiusNm: 0, maxAgeSec: 60 });
        expect(source.filters.near).toBeNull();
    });
});
