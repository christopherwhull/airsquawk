const { TrackStore, parsePositionQuery, currentPositions, distanceNm } = require('../lib/fdps-positions');

const at = seconds => new Date(Date.parse('2026-12-13T06:00:00Z') + seconds * 1000).toISOString();
const report = (seconds, extra = {}) => ({ lat: 41.9, lon: -87.9, altitudeFt: 10000, speedKt: 250, trackDeg: 90, time: at(seconds), ...extra });

describe('TrackStore', () => {
    test('keeps points at least the spacing apart and skips late reports', () => {
        const store = new TrackStore({ spacingMs: 30 * 1000 });
        expect(store.add('g', report(0))).toBe(true);
        expect(store.add('g', report(12))).toBe(false);
        expect(store.add('g', report(-60))).toBe(false);
        expect(store.add('g', report(31))).toBe(true);
        expect(store.get('g').map(p => p.time)).toEqual([at(0), at(31)]);
        expect(store.get('g')[0]).toEqual({ time: at(0), lat: 41.9, lon: -87.9, altitudeFt: 10000, speedKt: 250, trackDeg: 90 });
    });

    test('drops points older than the window and caps the number of points', () => {
        const store = new TrackStore({ windowMs: 5 * 60 * 1000, spacingMs: 60 * 1000, maxPoints: 3 });
        for (let minute = 0; minute <= 10; minute++) store.add('g', report(minute * 60));
        expect(store.get('g').map(p => p.time)).toEqual([at(480), at(540), at(600)]);

        const wide = new TrackStore({ windowMs: 5 * 60 * 1000, spacingMs: 60 * 1000, maxPoints: 100 });
        for (let minute = 0; minute <= 10; minute++) wide.add('g', report(minute * 60));
        expect(wide.get('g')).toHaveLength(6);
    });

    test('ignores reports without a time or coordinates', () => {
        const store = new TrackStore();
        expect(store.add('g', { lat: 1, lon: 2 })).toBe(false);
        expect(store.add('g', { time: at(0), lat: 'x', lon: 2 })).toBe(false);
        expect(store.add(null, report(0))).toBe(false);
    });

    test('prunes old tracks and tracks for flights no longer held', () => {
        const store = new TrackStore({ windowMs: 10 * 60 * 1000 });
        store.add('old', report(0));
        store.add('kept', report(1200));
        store.add('gone', report(1200));
        const now = Date.parse(at(1300));
        expect(store.prune(now, new Set(['old', 'kept']))).toBe(2);
        expect([...store.tracks.keys()]).toEqual(['kept']);
    });

    test('round-trips a snapshot', () => {
        const store = new TrackStore();
        store.add('g', report(0));
        const restored = new TrackStore();
        expect(restored.load(JSON.parse(JSON.stringify(store.snapshot())), Date.parse(at(60)))).toBe(1);
        expect(restored.get('g')).toEqual(store.get('g'));
    });
});

describe('parsePositionQuery', () => {
    test('defaults to reports up to 120 s old, anywhere', () => {
        expect(parsePositionQuery({})).toEqual({ filters: { maxAgeSec: 120 } });
    });

    test('reads bbox, radius and maxAge', () => {
        expect(parsePositionQuery({ bbox: '41,-88,42,-87', maxAge: '0' }).filters)
            .toEqual({ maxAgeSec: 0, bbox: { minLat: 41, minLon: -88, maxLat: 42, maxLon: -87 } });
        expect(parsePositionQuery({ lat: '41.6', lon: '-86.7' }).filters.near).toEqual({ lat: 41.6, lon: -86.7, radiusNm: 250 });
    });

    test('rejects bad values', () => {
        expect(parsePositionQuery({ bbox: '1,2,3' }).error).toMatch(/bbox/);
        expect(parsePositionQuery({ bbox: '42,-88,41,-87' }).error).toMatch(/minimums/);
        expect(parsePositionQuery({ lat: '41' }).error).toMatch(/lat and lon/);
        expect(parsePositionQuery({ lat: '41', lon: '-87', radiusNm: '0' }).error).toMatch(/radiusNm/);
        expect(parsePositionQuery({ maxAge: '-5' }).error).toMatch(/maxAge/);
    });
});

describe('currentPositions', () => {
    const now = Date.parse(at(100));
    const flights = [
        { key: 'a', gufi: 'a', callsign: 'UAL1', aircraftAddress: 'A1B2C3', departure: 'KORD', position: report(90, { lat: 41.98, lon: -87.9 }) },
        { key: 'b', gufi: 'b', callsign: 'DAL2', position: report(0, { lat: 33.6, lon: -84.4 }) },
        { key: 'c', gufi: 'c', callsign: 'SWA3', position: report(95, { lat: 33.9, lon: -118.4 }) },
        { key: 'd', gufi: 'd', callsign: 'NOPOS' },
    ];

    test('returns fresh positions, freshest first, with a lower-case hex', () => {
        const positions = currentPositions(flights, { maxAgeSec: 60 }, now);
        expect(positions.map(p => p.callsign)).toEqual(['SWA3', 'UAL1']);
        expect(positions[1]).toMatchObject({ hex: 'a1b2c3', ageSeconds: 10, departure: 'KORD' });
    });

    test('maxAge 0 includes old reports', () => {
        expect(currentPositions(flights, { maxAgeSec: 0 }, now)).toHaveLength(3);
    });

    test('filters by bbox and by radius', () => {
        const bbox = { minLat: 40, minLon: -90, maxLat: 43, maxLon: -86 };
        expect(currentPositions(flights, { maxAgeSec: 0, bbox }, now).map(p => p.callsign)).toEqual(['UAL1']);
        const near = currentPositions(flights, { maxAgeSec: 0, near: { lat: 41.6, lon: -86.7, radiusNm: 100 } }, now);
        expect(near.map(p => p.callsign)).toEqual(['UAL1']);
        expect(near[0].distanceNm).toBeCloseTo(distanceNm(41.6, -86.7, 41.98, -87.9), 1);
    });

    test('distanceNm is about 60 nm per degree of latitude', () => {
        expect(distanceNm(41, -87, 42, -87)).toBeCloseTo(60.04, 1);
    });
});
