const fs = require('fs');
const os = require('os');
const path = require('path');
const {
    arincLatLon, arincVariation, cifpEffective, selectCifpZip, parseCifp, readZipEntry, buildNavDb,
    createNavDbLoader, describeNavDb, CIFP_PAGE,
} = require('../lib/nas-navdb');
const { fixtureText, makeZip } = require('./helpers/cifp-fixture');

describe('ARINC 424 fields', () => {
    test('latitude and longitude', () => {
        expect(arincLatLon('N41214953', 'W087113173')).toEqual([41.36376, -87.19215]);
        expect(arincLatLon('S33561200', 'E151103400')).toEqual([-33.93667, 151.17611]);
        expect(arincLatLon('         ', 'W087113173')).toBeNull();
    });

    test('declination and variation, east positive', () => {
        expect(arincVariation('E0080')).toBe(8);
        expect(arincVariation('W0044')).toBeCloseTo(-4.4);
        expect(arincVariation('     ')).toBeNull();
    });
});

describe('CIFP cycles', () => {
    test('a CIFP_YYMMDD.zip takes effect at 0901Z on its date', () => {
        expect(cifpEffective('CIFP_261126.zip').toISOString()).toBe('2026-11-26T09:01:00.000Z');
        expect(cifpEffective('tools/CIFP_261226.ZIP').toISOString()).toBe('2026-12-26T09:01:00.000Z');
        expect(cifpEffective('cifp_current.zip')).toBeNull();
    });

    test('the newest cycle in effect is chosen; a next cycle dropped in early waits for its date', () => {
        const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cifp-select-'));
        try {
            for (const name of ['CIFP_261029.zip', 'CIFP_261126.zip', 'CIFP_261226.zip', 'notes.txt']) fs.writeFileSync(path.join(dir, name), '');
            expect(selectCifpZip(dir, Date.parse('2026-12-13T12:00:00Z'))).toMatchObject({ name: 'CIFP_261126.zip', upcoming: false });
            expect(selectCifpZip(dir, Date.parse('2026-12-26T08:59:00Z')).name).toBe('CIFP_261126.zip');
            expect(selectCifpZip(dir, Date.parse('2026-12-26T09:01:00Z')).name).toBe('CIFP_261226.zip');
            expect(selectCifpZip(dir, Date.parse('2026-01-01T00:00:00Z'))).toMatchObject({ name: 'CIFP_261029.zip', upcoming: true });
        } finally {
            fs.rmSync(dir, { recursive: true, force: true });
        }
    });

    test('no CIFP zip, or no directory: null', () => {
        expect(selectCifpZip(path.join(os.tmpdir(), 'no-such-dir-for-cifp'))).toBeNull();
    });
});

describe('parseCifp', () => {
    const db = parseCifp(fixtureText());

    test('reads the cycle from the header and records where the data comes from', () => {
        expect(db.source).toMatchObject({ cycle: '2612', created: '05-NOV-2026', page: CIFP_PAGE });
    });

    test('indexes fixes, navaids (with declination), terminal waypoints and airports', () => {
        expect(db.fixes.ALPHA).toEqual([[40.5, -89, 'W']]);
        expect(db.fixes.ABC).toEqual([[41, -88, 'V', 5]]);
        expect(db.fixes.TERMA).toEqual([[42.5, -85.5, 'T']]);
        expect(db.fixes.DUPE).toHaveLength(2);
        expect(db.airports.KAAA).toEqual([40, -90]);
        expect(db.alias).toEqual({ AAA: 'KAAA' });
    });

    test('joins airway segments that meet at a fix', () => {
        expect(db.airways.J1).toHaveLength(1);
        expect(db.airways.J1[0].map(p => p[0])).toEqual(['ALPHA', 'ABC', 'BRAVO', 'CHRLI']);
    });

    test('keeps SID and STAR common routes and enroute transitions, not runway transitions', () => {
        const sid = db.sids.KAAA.DEPRT1;
        expect(sid.c.map(p => p[0])).toEqual(['ALPHA']);
        expect(Object.keys(sid.t)).toEqual(['BRAVO']);
        expect(sid.t.BRAVO.map(p => p[0])).toEqual(['ABC', 'BRAVO']);
        const star = db.stars.KBBB.ARRVL2;
        expect(star.t.CHRLI).toEqual([['CHRLI', 42, -86], ['TERMA', 42.5, -85.5]]);
        expect(star.c.map(p => p[0])).toEqual(['TERMA', 'DELTA']);
        expect(db.counts).toMatchObject({ airports: 2, airways: 1, procedures: 2 });
    });
});

describe('zip reading and the loader', () => {
    let dir;
    beforeEach(() => { dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cifp-loader-')); });
    afterEach(() => fs.rmSync(dir, { recursive: true, force: true }));

    test('readZipEntry and buildNavDb read FAACIFP18 out of the zip', () => {
        const zip = path.join(dir, 'CIFP_261126.zip');
        fs.writeFileSync(zip, makeZip({ 'CIFP Readme 2612.pdf': 'readme', FAACIFP18: fixtureText() }));
        expect(readZipEntry(zip, 'CIFP Readme 2612.pdf').toString()).toBe('readme');
        const db = buildNavDb(zip);
        expect(db.source).toMatchObject({ zip: 'CIFP_261126.zip', effective: '2026-11-26T09:01:00.000Z', cycle: '2612' });
        expect(describeNavDb(db)).toMatch(/^FAA CIFP cycle 2612 \(CIFP_261126\.zip, effective 2026-11-26\)/);
        expect(() => readZipEntry(zip, 'MISSING')).toThrow(/MISSING not found/);
    });

    test('builds and saves the index, reuses it, and switches when the next cycle takes effect', () => {
        const file = path.join(dir, 'runtime', 'nas-navdb.json');
        fs.writeFileSync(path.join(dir, 'CIFP_261126.zip'), makeZip({ FAACIFP18: fixtureText() }));
        fs.writeFileSync(path.join(dir, 'CIFP_261226.zip'), makeZip({ FAACIFP18: fixtureText().replace('092612', '092613') }));
        const log = jest.fn();
        const loader = createNavDbLoader({ zipDir: dir, file, log });

        const december = Date.parse('2026-12-13T00:00:00Z');
        expect(loader.refresh(december).source.cycle).toBe('2612');
        expect(fs.existsSync(file)).toBe(true);
        expect(log).toHaveBeenCalledTimes(1);

        // A new loader reads the saved index instead of building again
        const again = createNavDbLoader({ zipDir: dir, file, log });
        expect(again.get(december).source.zip).toBe('CIFP_261126.zip');
        expect(log).toHaveBeenCalledTimes(1);

        expect(loader.refresh(Date.parse('2026-12-26T10:00:00Z')).source.cycle).toBe('2613');
        expect(JSON.parse(fs.readFileSync(file, 'utf8')).source.zip).toBe('CIFP_261226.zip');
    });

    test('no zip and no saved index: null without a log line, checked again only after recheckMs', () => {
        const log = jest.fn();
        const loader = createNavDbLoader({ zipDir: dir, file: path.join(dir, 'nas-navdb.json'), log, recheckMs: 60000 });
        expect(loader.get(1000000)).toBeNull();
        expect(loader.get(1030000)).toBeNull();
        expect(log).not.toHaveBeenCalled();
        fs.writeFileSync(path.join(dir, 'CIFP_261126.zip'), makeZip({ FAACIFP18: fixtureText() }));
        expect(loader.get(1030000)).toBeNull();
        expect(loader.get(Date.parse('2026-12-13T00:00:00Z')).source.cycle).toBe('2612');
    });

    test('a broken zip is reported, not thrown', () => {
        fs.writeFileSync(path.join(dir, 'CIFP_261126.zip'), 'not a zip');
        const log = jest.fn();
        const loader = createNavDbLoader({ zipDir: dir, file: path.join(dir, 'nas-navdb.json'), log });
        expect(loader.refresh(Date.parse('2026-12-13T00:00:00Z'))).toBeNull();
        expect(log).toHaveBeenCalledWith(expect.stringMatching(/CIFP nav data unavailable: .*not a zip file/));
    });
});
