const { expandNasRoute, parseLatLon, parseFixRadialDistance, projectNm, distanceNm } = require('../lib/nas-route');
const { fixtureNavDb } = require('./helpers/cifp-fixture');

const ids = list => list.map(w => w.id);

describe('NAS route point formats', () => {
    test('latitude/longitude tokens', () => {
        expect(parseLatLon('4017N/08512W')).toEqual([40.28333, -85.2]);
        expect(parseLatLon('40N/085W')).toEqual([40, -85]);
        expect(parseLatLon('401730N/0851215W')).toEqual([40.29167, -85.20417]);
        expect(parseLatLon('4017/08512')).toEqual([40.28333, -85.2]);
        expect(parseLatLon('0500S/18000E')).toEqual([-5, 180]);
        expect(parseLatLon('BOONE')).toBeNull();
        expect(parseLatLon('1234567')).toBeNull();
    });

    test('fix-radial-distance tokens', () => {
        expect(parseFixRadialDistance('PUB033019')).toEqual({ base: 'PUB', radial: 33, distanceNm: 19 });
        expect(parseFixRadialDistance('LINND203122')).toEqual({ base: 'LINND', radial: 203, distanceNm: 122 });
        expect(parseFixRadialDistance('BOONE')).toBeNull();
        expect(parseFixRadialDistance('ABC400010')).toBeNull();
    });

    test('projectNm goes the given distance on the given bearing', () => {
        const [lat, lon] = projectNm(41, -88, 95, 30);
        expect(distanceNm(41, -88, lat, lon)).toBeCloseTo(30, 1);
        expect(lat).toBeLessThan(41);
        expect(lon).toBeGreaterThan(-88);
    });
});

describe('expandNasRoute', () => {
    const db = fixtureNavDb();

    test('SID to its transition fix, then STAR from its transition fix', () => {
        const r = expandNasRoute('KAAA.DEPRT1.BRAVO..CHRLI.ARRVL2.KBBB/0100', db);
        expect(r).toMatchObject({ dep: 'KAAA', dst: 'KBBB', dep_lat: 40, dep_lon: -90, dst_lat: 43, dst_lon: -85, sid: 'DEPRT1', star: 'ARRVL2' });
        expect(ids(r.sid_waypoints)).toEqual(['ALPHA', 'ABC', 'BRAVO']);
        expect(r.waypoints).toEqual([]);
        expect(ids(r.star_waypoints)).toEqual(['CHRLI', 'TERMA', 'DELTA']);
        expect(r.star_waypoints[1]).toEqual({ id: 'TERMA', lat: 42.5, lon: -85.5 });
        expect(r.unresolved).toEqual([]);
    });

    test('airways are followed fix by fix, across segments that meet, in either direction', () => {
        expect(ids(expandNasRoute('KAAA..ALPHA.J1.CHRLI..KBBB', db).waypoints)).toEqual(['ALPHA', 'ABC', 'BRAVO', 'CHRLI']);
        expect(ids(expandNasRoute('KBBB..CHRLI.J1.ALPHA..KAAA', db).waypoints)).toEqual(['CHRLI', 'BRAVO', 'ABC', 'ALPHA']);
    });

    test('present position (./.), latitude/longitude and fix-radial-distance points', () => {
        const r = expandNasRoute('KAAA./.ABC090030..4130N/08700W..CHRLI.ARRVL2.KBBB', db);
        expect(ids(r.waypoints)).toEqual(['ABC090030', '4130N/08700W']);
        const frd = r.waypoints[0];
        // 30 nm out on the ABC 090 radial: 095 true with ABC's 5 degrees east declination
        expect(distanceNm(41, -88, frd.lat, frd.lon)).toBeCloseTo(30, 1);
        expect(frd.lat).toBeLessThan(41);
        expect(r.waypoints[1]).toEqual({ id: '4130N/08700W', lat: 41.5, lon: -87 });
        expect(ids(r.star_waypoints)).toEqual(['CHRLI', 'TERMA', 'DELTA']);
    });

    test('a name used twice resolves to the candidate near the route', () => {
        const r = expandNasRoute('KAAA..DUPE..KBBB', db);
        expect(r.waypoints).toEqual([{ id: 'DUPE', lat: 41.2, lon: -87.8 }]);
    });

    test('a foreign leg: unknown names are reported, and a US namesake far from the route is dropped', () => {
        const r = expandNasRoute('KAAA..ALPHA..5000N/03000W..FORGN..DUPE..EGLL/0700', db);
        expect(ids(r.waypoints)).toEqual(['ALPHA', '5000N/03000W']);
        expect(r.unresolved).toEqual(['FORGN', 'DUPE', 'EGLL']);
        expect(r.dst).toBeUndefined();
    });

    test('long directs between known fixes are kept, also as the last US fix before a foreign leg', () => {
        const r = expandNasRoute('KAAA./.ALPHA..FARAW..KBBB', db);
        expect(ids(r.waypoints)).toEqual(['ALPHA', 'FARAW']);
        expect(r.unresolved).toEqual([]);
        const leaving = expandNasRoute('EGLL./.ALPHA..FARAW.UT100.FORGN..MMMX', db);
        expect(ids(leaving.waypoints)).toEqual(['ALPHA', 'FARAW']);
        expect(leaving.unresolved).toEqual(['UT100', 'EGLL', 'FORGN', 'MMMX']);
    });

    test('a US namesake straight after an oceanic point, far from it, is dropped', () => {
        const r = expandNasRoute('KAAA..ALPHA..4000N/03000W..FARAW..EGLL', db);
        expect(ids(r.waypoints)).toEqual(['ALPHA', '4000N/03000W']);
        expect(r.unresolved).toEqual(['FARAW', 'EGLL']);
    });

    test('airport suffixes (* and /HHMM), FAA identifiers, and the flight plan airports as a fallback', () => {
        expect(expandNasRoute('KAAA*..ALPHA..KBBB*/0100', db)).toMatchObject({ dep: 'KAAA', dst: 'KBBB', unresolved: [] });
        expect(expandNasRoute('AAA..ALPHA..KBBB', db).dep).toBe('KAAA');
        const r = expandNasRoute('ALPHA..CHRLI', db, { departure: 'KAAA', arrival: 'KBBB' });
        expect(r).toMatchObject({ dep: 'KAAA', dst: 'KBBB' });
        expect(ids(r.waypoints)).toEqual(['ALPHA', 'CHRLI']);
    });

    test('an unknown procedure or airway is drawn direct and reported', () => {
        const r = expandNasRoute('KAAA.NOPRC5.ALPHA.Q99.CHRLI..KBBB', db);
        expect(ids(r.waypoints)).toEqual(['ALPHA', 'CHRLI']);
        expect(r.unresolved).toEqual(['NOPRC5', 'Q99']);
    });

    test('no route: only the airports; no nav data: empty lists', () => {
        expect(expandNasRoute(undefined, db, { departure: 'KAAA', arrival: 'KBBB' })).toMatchObject({
            dep: 'KAAA', dst: 'KBBB', dep_lat: 40, dst_lat: 43, waypoints: [], sid_waypoints: [], star_waypoints: [],
        });
        expect(expandNasRoute('KAAA..ALPHA..KBBB', null)).toEqual({ sid_waypoints: [], waypoints: [], star_waypoints: [], unresolved: [] });
    });
});
