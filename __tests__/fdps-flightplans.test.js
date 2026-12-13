const { FlightPlanStore, findFlightPlans, filterFlightPlans } = require('../lib/fdps-flightplans');

const GUFI = '2944bf55-fb8c-4024-9e51-7e9f35f02025';

const filed = {
    gufi: GUFI,
    callsign: 'DAL8924',
    source: 'FH',
    timestamp: '2026-12-13T05:41:01Z',
    status: 'PROPOSED',
    departure: 'KSLC',
    arrival: 'KDEN',
    departureTime: { estimated: '2026-12-13T06:30:00Z' },
    route: 'KSLC.RUGGD3.PERTY..KAMPR.LONGZ4.KDEN/0058',
    aircraftType: 'B752',
    aircraftAddress: 'A6893E',
    registration: 'N649DL',
    requestedAltitudeFt: 31000,
};

const track = {
    gufi: GUFI,
    callsign: 'DAL8924',
    source: 'TH',
    timestamp: '2026-12-13T06:41:00Z',
    status: 'ACTIVE',
    departureTime: { actual: '2026-12-13T06:33:00Z' },
    assignedAltitudeFt: 24000,
    position: { lat: 40.79, lon: -111.97, altitudeFt: 12000, time: '2026-12-13T06:40:55Z' },
};

describe('FlightPlanStore', () => {
    test('merges messages for the same GUFI and keeps the filed plan', () => {
        const store = new FlightPlanStore();
        store.update(filed, '2026-12-13T05:41:02Z');
        const record = store.update(track, '2026-12-13T06:41:02Z');

        expect(store.size).toBe(1);
        expect(record).toMatchObject({
            callsign: 'DAL8924',
            route: filed.route,
            aircraftType: 'B752',
            status: 'ACTIVE',
            assignedAltitudeFt: 24000,
            departureTime: { estimated: '2026-12-13T06:30:00Z', actual: '2026-12-13T06:33:00Z' },
            position: track.position,
            messageTypes: ['FH', 'TH'],
            lastMessageType: 'TH',
            planSource: 'FH',
            messageCount: 2,
            firstSeen: '2026-12-13T05:41:02Z',
            updatedAt: '2026-12-13T06:41:02Z',
        });
    });

    test('an older message fills gaps but does not overwrite newer values', () => {
        const store = new FlightPlanStore();
        store.update(track);
        const record = store.update({ ...filed, status: 'PROPOSED', timestamp: '2026-12-13T05:41:01Z' });
        expect(record.status).toBe('ACTIVE');
        expect(record.route).toBe(filed.route);
        expect(record.lastMessageType).toBe('TH');
        expect(record.departureTime).toEqual({ estimated: '2026-12-13T06:30:00Z', actual: '2026-12-13T06:33:00Z' });
    });

    test('keeps the latest position even when a newer message has an older position', () => {
        const store = new FlightPlanStore();
        store.update(track);
        const record = store.update({ gufi: GUFI, timestamp: '2026-12-13T06:42:00Z', position: { lat: 1, lon: 2, time: '2026-12-13T06:30:00Z' } });
        expect(record.position).toEqual(track.position);
    });

    test('ignores records without a GUFI or flight plan id, and falls back to the flight plan id', () => {
        const store = new FlightPlanStore();
        expect(store.update({ callsign: 'ABC1' })).toBeNull();
        expect(store.update({ flightPlanId: 'KU2046115b', callsign: 'ABC1' }).key).toBe('fp:KU2046115b');
    });

    test('finds flights by callsign, ICAO hex or registration ignoring case and spaces', () => {
        const store = new FlightPlanStore();
        store.update(filed);
        expect(store.find('dal8924')).toHaveLength(1);
        expect(store.find('a6893e')).toHaveLength(1);
        expect(store.find('N649 DL')).toHaveLength(1);
        expect(store.find(GUFI)).toHaveLength(1);
        expect(store.find('UAL1')).toHaveLength(0);
        expect(store.find('')).toHaveLength(0);
    });

    test('prunes stale flights and finished flights sooner', () => {
        const hour = 60 * 60 * 1000;
        const now = Date.parse('2026-12-13T12:00:00Z');
        const store = new FlightPlanStore({ maxAgeMs: 6 * hour, finishedAgeMs: hour });
        store.update({ gufi: 'old', status: 'ACTIVE' }, '2026-12-13T05:00:00Z');
        store.update({ gufi: 'cancelled', status: 'CANCELLED' }, '2026-12-13T10:30:00Z');
        store.update({ gufi: 'current', status: 'ACTIVE' }, '2026-12-13T10:30:00Z');
        expect(store.prune(now)).toBe(2);
        expect([...store.flights.keys()]).toEqual(['current']);
    });

    test('restores a snapshot', () => {
        const store = new FlightPlanStore();
        store.update(filed, new Date().toISOString());
        const restored = new FlightPlanStore();
        expect(restored.load(JSON.parse(JSON.stringify(store.snapshot())))).toBe(1);
        expect(restored.find('DAL8924')[0].route).toBe(filed.route);
    });
});

describe('snapshot queries', () => {
    const flights = [
        { key: 'a', callsign: 'UAL1', departure: 'KORD', arrival: 'KDEN', status: 'ACTIVE', route: 'R', updatedAt: '2026-12-13T06:00:00Z' },
        { key: 'b', callsign: 'UAL22', departure: 'KORD', arrival: 'KSFO', status: 'PROPOSED', updatedAt: '2026-12-13T07:00:00Z' },
        { key: 'c', callsign: 'DAL3', departure: 'KATL', arrival: 'KDEN', status: 'ACTIVE', route: 'R', updatedAt: '2026-12-13T05:00:00Z' },
    ];

    test('findFlightPlans returns the newest match first', () => {
        const repeat = [...flights, { key: 'd', callsign: 'UAL1', updatedAt: '2026-12-13T08:00:00Z' }];
        expect(findFlightPlans(repeat, 'ual1').map(f => f.key)).toEqual(['d', 'a']);
    });

    test('filterFlightPlans filters by airport, status, callsign prefix and route', () => {
        expect(filterFlightPlans(flights, { dep: 'kord' }).map(f => f.key)).toEqual(['b', 'a']);
        expect(filterFlightPlans(flights, { arr: 'KDEN', status: 'active' }).map(f => f.key)).toEqual(['a', 'c']);
        expect(filterFlightPlans(flights, { callsign: 'UAL2' }).map(f => f.key)).toEqual(['b']);
        expect(filterFlightPlans(flights, { withRoute: true }).map(f => f.key)).toEqual(['a', 'c']);
        expect(filterFlightPlans(flights).map(f => f.key)).toEqual(['b', 'a', 'c']);
    });
});
