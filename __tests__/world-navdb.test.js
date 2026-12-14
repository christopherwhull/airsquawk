const { mergeNavDbs } = require('../lib/world-navdb');
const { expandNasRoute } = require('../lib/nas-route');

const cifp = {
    source: { cycle: '2612' },
    fixes: { KTN: [[55.35, -131.71, 'V']], BOSCO: [[40.0, -80.0, 'W']] },
    airports: { KJFK: [40.64, -73.78] },
    alias: {},
    airways: { J1: [[['AAA', 30, -90], ['BBB', 31, -90]]] },
    sids: {},
    stars: {},
};
const world = {
    source: { kind: 'littlenavmap', file: 'x.sqlite' },
    counts: { names: 4, airports: 2, airways: 2 },
    fixes: {
        KTN: [[55.35001, -131.71001, 'V'], [34.21, 37.26, 'V']],   // US copy (dropped) and Syria
        ADKAR: [[36.9, 36.5, 'W']],
        ZELAF: [[32.95, 38.0, 'W']],
        BOSCO: [[40.0, -80.0, 'W']],
    },
    airports: { KJFK: [9, 9], OMAA: [24.43, 54.65] },
    alias: {},
    airways: {
        J1: [[['AAA', 30, -90], ['BBB', 31, -90]], [['XXX', 10, 10], ['YYY', 11, 11]]],
        UL601: [[['ADKAR', 36.9, 36.5], ['ZELAF', 32.95, 38.0]]],
    },
    sids: {},
    stars: {},
};

describe('mergeNavDbs', () => {
    const m = mergeNavDbs(cifp, world);

    test('keeps CIFP places first and adds only the world places it lacks', () => {
        expect(m.fixes.KTN).toEqual([[55.35, -131.71, 'V'], [34.21, 37.26, 'V']]);
        expect(m.fixes.BOSCO).toEqual([[40.0, -80.0, 'W']]);
        expect(m.fixes.ADKAR).toEqual([[36.9, 36.5, 'W']]);
    });

    test('CIFP airports win; world airports fill in', () => {
        expect(m.airports.KJFK).toEqual([40.64, -73.78]);
        expect(m.airports.OMAA).toEqual([24.43, 54.65]);
    });

    test('adds world airways, and world segments of a CIFP airway name only when they share no fix', () => {
        expect(m.airways.UL601).toHaveLength(1);
        expect(m.airways.J1).toEqual([[['AAA', 30, -90], ['BBB', 31, -90]], [['XXX', 10, 10], ['YYY', 11, 11]]]);
    });

    test('notes the world source and leaves the inputs alone', () => {
        expect(m.world).toMatchObject({ kind: 'littlenavmap', counts: world.counts });
        expect(m.source).toBe(cifp.source);
        expect(cifp.fixes.KTN).toHaveLength(1);
    });

    test('either side alone is returned as is', () => {
        expect(mergeNavDbs(cifp, null)).toBe(cifp);
        expect(mergeNavDbs(null, world)).toBe(world);
    });

    test('world SIDs and STARs fill airports and names the CIFP lacks; CIFP procedures win', () => {
        const c = { ...cifp, stars: { KJFK: { PUCKY1: { c: [['PUCKY', 40.9, -74.1]] } } } };
        const w = { ...world, stars: {
            KJFK: { PUCKY1: { c: [['XX', 0, 0]] }, OTHER1: { c: [['YY', 1, 1]] } },
            LEMD: { RIDA5C: { c: [['RIDAV', 41.0, -3.2], ['ASBIN', 40.7, -3.4]] } },
        } };
        const merged = mergeNavDbs(c, w);
        expect(merged.stars.KJFK.PUCKY1.c[0][0]).toBe('PUCKY');
        expect(merged.stars.KJFK.OTHER1).toBeDefined();
        expect(merged.stars.LEMD.RIDA5C).toBeDefined();
    });

    test('a filed 7-character procedure name finds its 6-character database form (RIDAV5C -> RIDA5C)', () => {
        const merged = mergeNavDbs(cifp, { ...world,
            fixes: { ...world.fixes, RIDAV: [[41.0, -3.2, 'W']] },
            airports: { ...world.airports, LEMD: [40.47, -3.56] },
            stars: { LEMD: { RIDA5C: { c: [['RIDAV', 41.0, -3.2], ['ASBIN', 40.7, -3.4]] } } } });
        const r = expandNasRoute('ZELAF..RIDAV.RIDAV5C.LEMD', merged, {});
        expect(r.star).toBe('RIDAV5C');
        expect(r.star_waypoints.map(w => w.id)).toEqual(['RIDAV', 'ASBIN']);
        expect(r.unresolved).toEqual([]);
    });

    test('a foreign leg is placed with the world data, choosing the nearby copy of a repeated name', () => {
        const r = expandNasRoute('ADKAR..KTN..ZELAF..OMAA', m, {});
        expect(r.unresolved).toEqual([]);
        expect(r.waypoints.find(w => w.id === 'KTN')).toMatchObject({ lat: 34.21, lon: 37.26 });
        expect(r.dst).toBe('OMAA');
    });
});
