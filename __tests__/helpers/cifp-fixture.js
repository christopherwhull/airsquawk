/**
 * A tiny made-up FAACIFP18 (ARINC 424 columns as lib/nas-navdb.js reads them), and a zip writer,
 * for the CIFP and NAS route tests. Every ident and position here is invented: real CIFP data
 * stays out of the repository.
 *
 *   KAAA (40.0, -90.0)  ALPHA (40.5, -89.0)  ABC VOR (41.0, -88.0, declination E5.0)
 *   BRAVO (41.5, -87.0)  CHRLI (42.0, -86.0)  TERMA (KBBB terminal, 42.5, -85.5)
 *   DELTA (42.75, -85.25)  KBBB (43.0, -85.0)  FARAW (30.0, -120.0)
 *   DUPE: two VHF navaids, (41.2, -87.8) and (30.0, -100.0)
 *   J1: ALPHA ABC BRAVO (end) + BRAVO CHRLI   (two segments that meet at BRAVO)
 *   DEPRT1 SID at KAAA: common ALPHA; transition BRAVO: ABC BRAVO; runway transition RW09: GHOST
 *   ARRVL2 STAR at KBBB: transition CHRLI: CHRLI TERMA; common TERMA DELTA
 */

const zlib = require('zlib');

const pad = (n, width) => String(n).padStart(width, '0');

function arincLat(lat) {
    const a = Math.abs(lat);
    const d = Math.floor(a);
    const m = Math.floor((a - d) * 60 + 1e-9);
    const s = Math.round(((a - d) * 60 - m) * 6000);
    return `${lat < 0 ? 'S' : 'N'}${pad(d, 2)}${pad(m, 2)}${pad(s, 4)}`;
}

function arincLon(lon) {
    const a = Math.abs(lon);
    const d = Math.floor(a);
    const m = Math.floor((a - d) * 60 + 1e-9);
    const s = Math.round(((a - d) * 60 - m) * 6000);
    return `${lon < 0 ? 'W' : 'E'}${pad(d, 3)}${pad(m, 2)}${pad(s, 4)}`;
}

/** A 132-column record with text placed at 0-indexed columns. */
function record(fields) {
    const chars = Array(132).fill(' ');
    for (const [col, text] of fields) {
        for (let i = 0; i < text.length; i++) chars[col + i] = text[i];
    }
    return chars.join('');
}

const at = (lat, lon) => [[32, arincLat(lat)], [41, arincLon(lon)]];
const enroute = (ident, lat, lon) => record([[0, 'SUSA'], [4, 'EA'], [6, 'ENRT'], [13, ident], [19, 'K5'], ...at(lat, lon)]);
const vor = (ident, region, lat, lon, declination) => record([[0, 'SUSA'], [4, 'D '], [13, ident], [19, region], ...at(lat, lon), [74, declination]]);
const airport = (ident, faaId, lat, lon) => record([[0, 'SUSA'], [4, 'P '], [6, ident], [10, 'K5'], [12, 'A'], [13, faaId], ...at(lat, lon)]);
const terminal = (apt, ident, lat, lon) => record([[0, 'SUSA'], [4, 'P '], [6, apt], [10, 'K5'], [12, 'C'], [13, ident], [19, 'K5'], ...at(lat, lon)]);
const airwayPoint = (route, seq, fix, section, ends = false) => record([[0, 'SUSA'], [4, 'ER'], [13, route], [25, pad(seq, 4)],
    [29, fix], [34, 'K5'], [36, section], [38, '0'], [39, 'E'], [40, ends ? 'E' : ' ']]);
const leg = (apt, sub, name, routeType, transition, seq, fix, section) => record([[0, 'SUSA'], [4, 'P '], [6, apt], [10, 'K5'], [12, sub],
    [13, name], [19, routeType], [20, transition], [26, pad(seq, 3)], [29, fix], [34, 'K5'], [36, section], [38, '0']]);

function fixtureText() {
    return [
        'HDR01FAACIFP18      001P013203974092612  05-NOV-202612:30:21  U.S.A. DOT FAA',
        airport('KAAA', 'AAA', 40.0, -90.0),
        airport('KBBB', '   ', 43.0, -85.0),
        enroute('ALPHA', 40.5, -89.0),
        enroute('BRAVO', 41.5, -87.0),
        enroute('CHRLI', 42.0, -86.0),
        enroute('DELTA', 42.75, -85.25),
        enroute('FARAW', 30.0, -120.0),
        enroute('GHOST', 40.1, -89.9),
        vor('ABC', 'K5', 41.0, -88.0, 'E0050'),
        vor('DUPE', 'K5', 41.2, -87.8, 'W0020'),
        vor('DUPE', 'K4', 30.0, -100.0, 'E0080'),
        terminal('KBBB', 'TERMA', 42.5, -85.5),
        airwayPoint('J1', 10, 'ALPHA', 'EA'),
        airwayPoint('J1', 20, 'ABC', 'D '),
        airwayPoint('J1', 30, 'BRAVO', 'EA', true),
        airwayPoint('J1', 40, 'BRAVO', 'EA'),
        airwayPoint('J1', 50, 'CHRLI', 'EA', true),
        leg('KAAA', 'D', 'DEPRT1', '1', 'RW09', 10, 'GHOST', 'EA'),
        leg('KAAA', 'D', 'DEPRT1', '2', '', 10, 'ALPHA', 'EA'),
        leg('KAAA', 'D', 'DEPRT1', '3', 'BRAVO', 10, 'ABC', 'D '),
        leg('KAAA', 'D', 'DEPRT1', '3', 'BRAVO', 20, 'BRAVO', 'EA'),
        leg('KBBB', 'E', 'ARRVL2', '1', 'CHRLI', 10, 'CHRLI', 'EA'),
        leg('KBBB', 'E', 'ARRVL2', '1', 'CHRLI', 20, 'TERMA', 'PC'),
        leg('KBBB', 'E', 'ARRVL2', '2', '', 10, 'TERMA', 'PC'),
        leg('KBBB', 'E', 'ARRVL2', '2', '', 20, 'DELTA', 'EA'),
    ].join('\r\n') + '\r\n';
}

/** A zip file (deflated entries) holding { name: Buffer|string }. */
function makeZip(entries) {
    const locals = [];
    const centrals = [];
    let offset = 0;
    for (const [name, content] of Object.entries(entries)) {
        const raw = Buffer.isBuffer(content) ? content : Buffer.from(content, 'latin1');
        const data = zlib.deflateRawSync(raw);
        const nameBuf = Buffer.from(name, 'utf8');
        const local = Buffer.alloc(30);
        local.writeUInt32LE(0x04034b50, 0);
        local.writeUInt16LE(20, 4);
        local.writeUInt16LE(8, 8);
        local.writeUInt32LE(data.length, 18);
        local.writeUInt32LE(raw.length, 22);
        local.writeUInt16LE(nameBuf.length, 26);
        const central = Buffer.alloc(46);
        central.writeUInt32LE(0x02014b50, 0);
        central.writeUInt16LE(20, 4);
        central.writeUInt16LE(20, 6);
        central.writeUInt16LE(8, 10);
        central.writeUInt32LE(data.length, 20);
        central.writeUInt32LE(raw.length, 24);
        central.writeUInt16LE(nameBuf.length, 28);
        central.writeUInt32LE(offset, 42);
        locals.push(local, nameBuf, data);
        centrals.push(central, nameBuf);
        offset += local.length + nameBuf.length + data.length;
    }
    const centralBuf = Buffer.concat(centrals);
    const end = Buffer.alloc(22);
    end.writeUInt32LE(0x06054b50, 0);
    end.writeUInt16LE(Object.keys(entries).length, 8);
    end.writeUInt16LE(Object.keys(entries).length, 10);
    end.writeUInt32LE(centralBuf.length, 12);
    end.writeUInt32LE(offset, 16);
    return Buffer.concat([...locals, centralBuf, end]);
}

/** The fixture parsed into a nav index, as lib/nas-navdb.js builds it. */
function fixtureNavDb() {
    const { parseCifp } = require('../../lib/nas-navdb');
    const db = parseCifp(fixtureText());
    db.source.zip = 'CIFP_261126.zip';
    return db;
}

module.exports = { fixtureText, fixtureNavDb, makeZip, record, arincLat, arincLon };
