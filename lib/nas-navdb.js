/**
 * FAA CIFP (Coded Instrument Flight Procedures) as a fix, airway and procedure index, used by
 * lib/nas-route.js to turn FDPS NAS route text into waypoints with coordinates.
 *
 * Getting the data: download the CIFP zip by hand from CIFP_PAGE (the FAA asks you to accept its
 * Customer Agreement first) and put it in tools/ as CIFP_YYMMDD.zip, YYMMDD being the cycle's
 * effective date. The newest cycle already in effect (from 0901Z on that date) is used, so the next
 * cycle's zip can go in early and takes over on its own. The index built from it is written to
 * runtime/nas-navdb.json. The CIFP and anything derived from it stay local: never commit them.
 *
 * FAACIFP18 is ARINC 424-18 with FAA exceptions (see the readme in the zip). Columns used here,
 * 0-indexed: section 4-5 (P records: subsection at 12, PN at 5), airport 6-9, ident 13-17,
 * ICAO region 19-20, latitude 32-40, longitude 41-50; legs and airway points: sequence 25-28
 * (airways) or 26-28 (procedures), fix 29-33, its region 34-35 and section 36-37.
 */

const fs = require('fs');
const path = require('path');
const zlib = require('zlib');

const CIFP_PAGE = 'https://www.faa.gov/air_traffic/flight_info/aeronav/digital_products/cifp/';
const NAVDB_VERSION = 1;
const DEFAULT_ZIP_DIR = path.join(__dirname, '..', 'tools');
const DEFAULT_DB_FILE = path.join(__dirname, '..', 'runtime', 'nas-navdb.json');

/** One file out of a zip archive, without a zip library (stored or deflated entries). */
function readZipEntry(zipPath, entryName) {
    const buf = fs.readFileSync(zipPath);
    let eocd = -1;
    for (let i = buf.length - 22; i >= Math.max(0, buf.length - 65557); i--) {
        if (buf.readUInt32LE(i) === 0x06054b50) { eocd = i; break; }
    }
    if (eocd < 0) throw new Error(`${zipPath} is not a zip file`);
    const count = buf.readUInt16LE(eocd + 10);
    let p = buf.readUInt32LE(eocd + 16);
    const names = [];
    for (let n = 0; n < count; n++) {
        if (buf.readUInt32LE(p) !== 0x02014b50) break;
        const method = buf.readUInt16LE(p + 10);
        const size = buf.readUInt32LE(p + 20);
        const nameLen = buf.readUInt16LE(p + 28);
        const extraLen = buf.readUInt16LE(p + 30);
        const commentLen = buf.readUInt16LE(p + 32);
        const local = buf.readUInt32LE(p + 42);
        const name = buf.toString('utf8', p + 46, p + 46 + nameLen);
        names.push(name);
        if (name === entryName || name.endsWith(`/${entryName}`)) {
            const start = local + 30 + buf.readUInt16LE(local + 26) + buf.readUInt16LE(local + 28);
            const data = buf.subarray(start, start + size);
            if (method === 0) return data;
            if (method === 8) return zlib.inflateRawSync(data);
            throw new Error(`${entryName} uses unsupported zip compression method ${method}`);
        }
        p += 46 + nameLen + extraLen + commentLen;
    }
    throw new Error(`${entryName} not found in ${zipPath} (has ${names.join(', ')})`);
}

/** When a CIFP_YYMMDD.zip cycle takes effect: 0901Z on that date. */
function cifpEffective(fileName) {
    const m = /^CIFP_(\d{2})(\d{2})(\d{2})\.zip$/i.exec(path.basename(String(fileName)));
    if (!m) return null;
    const time = Date.UTC(2000 + Number(m[1]), Number(m[2]) - 1, Number(m[3]), 9, 1);
    return Number.isFinite(time) ? new Date(time) : null;
}

/**
 * The CIFP zip to use from dir: the newest cycle in effect at now; when none is in effect yet,
 * the earliest one (marked upcoming). Null when dir has no CIFP_YYMMDD.zip.
 */
function selectCifpZip(dir = DEFAULT_ZIP_DIR, now = Date.now()) {
    let names;
    try { names = fs.readdirSync(dir); } catch { return null; }
    const cycles = names
        .map(name => ({ name, effective: cifpEffective(name) }))
        .filter(c => c.effective)
        .sort((a, b) => a.effective - b.effective);
    if (!cycles.length) return null;
    const inEffect = cycles.filter(c => c.effective.getTime() <= now);
    const pick = inEffect.length ? inEffect[inEffect.length - 1] : cycles[0];
    return { name: pick.name, file: path.join(dir, pick.name), effective: pick.effective.toISOString(), upcoming: !inEffect.length };
}

const round5 = v => Math.round(v * 1e5) / 1e5;

/** ARINC 424 'N41214953' / 'W087113173' (hemisphere, degrees, minutes, seconds x100). */
function arincLatLon(lat, lon) {
    const a = /^([NS])(\d{2})(\d{2})(\d{4})$/.exec(lat);
    const o = /^([EW])(\d{3})(\d{2})(\d{4})$/.exec(lon);
    if (!a || !o) return null;
    const la = (Number(a[2]) + Number(a[3]) / 60 + Number(a[4]) / 360000) * (a[1] === 'S' ? -1 : 1);
    const lo = (Number(o[2]) + Number(o[3]) / 60 + Number(o[4]) / 360000) * (o[1] === 'W' ? -1 : 1);
    return [round5(la), round5(lo)];
}

/** Station declination or magnetic variation 'E0080' / 'W0044' in degrees, east positive. */
function arincVariation(field) {
    const m = /^([EW])(\d{4})$/.exec(field);
    return m ? Number(m[2]) / 10 * (m[1] === 'W' ? -1 : 1) : null;
}

// SID and STAR route types (ARINC 424 5.7) grouped as the route expander uses them.
const SID_COMMON = new Set(['2', '5', 'M']);
const SID_ENROUTE = new Set(['3', '6', 'S', 'V']);
const STAR_ENROUTE = new Set(['1', '4', '7', 'F']);
const STAR_COMMON = new Set(['2', '5', '8', 'M']);

/** Builds the index from the text of FAACIFP18. */
function parseCifp(text) {
    const lines = text.split(/\r?\n/);
    const exact = new Map();          // 'EA|K5|BOONE', 'PC|KDEN|KAMPR', ... -> [lat, lon]
    const fixes = {};                 // name -> [[lat, lon, kind, declination?], ...]
    const airports = {};              // ident -> [lat, lon]
    const alias = {};                 // FAA identifier -> CIFP airport ident (ORD -> KORD)
    let cycle = null;
    let created = null;

    function addName(name, lat, lon, kind, declination) {
        const list = fixes[name] || (fixes[name] = []);
        if (list.some(c => Math.abs(c[0] - lat) < 0.001 && Math.abs(c[1] - lon) < 0.001)) return;
        list.push(declination != null ? [lat, lon, kind, declination] : [lat, lon, kind]);
    }

    // Pass 1: everything with a position.
    for (const line of lines) {
        if (line.startsWith('HDR01')) {
            const m = /(\d{4})\s+(\d{2}-[A-Z]{3}-\d{4})/.exec(line);
            if (m) { cycle = m[1]; created = m[2]; }
            continue;
        }
        if (line[0] !== 'S' || line.length < 51) continue;
        const section = line.slice(4, 6);
        if (section === 'EA') {
            const ident = line.slice(13, 18).trim();
            const ll = arincLatLon(line.slice(32, 41), line.slice(41, 51));
            if (!ident || !ll) continue;
            exact.set(`EA|${line.slice(19, 21)}|${ident}`, ll);
            addName(ident, ll[0], ll[1], 'W');
        } else if (section === 'D ' || section === 'DB') {
            const ident = line.slice(13, 17).trim();
            // VOR position, or the DME's for a DME-only facility
            const ll = arincLatLon(line.slice(32, 41), line.slice(41, 51)) || arincLatLon(line.slice(55, 64), line.slice(64, 74));
            if (!ident || !ll) continue;
            exact.set(`${section.trim()}|${line.slice(19, 21)}|${ident}`, ll);
            addName(ident, ll[0], ll[1], section === 'D ' ? 'V' : 'N', section === 'D ' ? arincVariation(line.slice(74, 79)) : null);
        } else if (section === 'PN') {
            const ident = line.slice(13, 17).trim();
            const ll = arincLatLon(line.slice(32, 41), line.slice(41, 51));
            if (!ident || !ll) continue;
            exact.set(`PN|${line.slice(6, 10).trim()}|${ident}`, ll);
            addName(ident, ll[0], ll[1], 'N');
        } else if (section === 'P ') {
            const sub = line[12];
            if (sub === 'A') {
                const ident = line.slice(6, 10).trim();
                const ll = arincLatLon(line.slice(32, 41), line.slice(41, 51));
                if (!ident || !ll) continue;
                airports[ident] = ll;
                const faaId = line.slice(13, 16).trim();
                if (faaId && faaId !== ident) alias[faaId] = ident;
            } else if (sub === 'C') {
                const ident = line.slice(13, 18).trim();
                const ll = arincLatLon(line.slice(32, 41), line.slice(41, 51));
                if (!ident || !ll) continue;
                exact.set(`PC|${line.slice(6, 10).trim()}|${ident}`, ll);
                addName(ident, ll[0], ll[1], 'T');
            }
        }
    }
    for (const [faaId, ident] of Object.entries(alias)) {
        if (airports[faaId]) delete alias[faaId];   // an airport of its own takes precedence
        else if (!airports[ident]) delete alias[faaId];
    }

    // The fix an airway point or procedure leg names, by its exact record when possible.
    function legFix(line, airport) {
        const ident = line.slice(29, 34).trim();
        if (!ident) return null;
        const region = line.slice(34, 36);
        const section = line.slice(36, 38);
        let key = null;
        if (section === 'EA') key = `EA|${region}|${ident}`;
        else if (section === 'D ') key = `D|${region}|${ident}`;
        else if (section === 'DB') key = `DB|${region}|${ident}`;
        else if (section === 'PC' || section === 'PN') key = `${section}|${airport}|${ident}`;
        let ll = key ? exact.get(key) : null;
        if (!ll && fixes[ident] && fixes[ident].length === 1) ll = fixes[ident][0];
        return ll ? [ident, ll[0], ll[1]] : null;
    }
    const primary = line => line[38] === '0' || line[38] === '1';

    // Pass 2: airways and SID/STAR legs.
    const airwayRows = new Map();     // 'USA|J98' -> [[seq, fix, endsSegment]]
    const procRows = { sids: {}, stars: {} };
    for (const line of lines) {
        if (line[0] !== 'S' || line.length < 40 || !primary(line)) continue;
        const section = line.slice(4, 6);
        if (section === 'ER') {
            const route = line.slice(13, 18).trim();
            const seq = Number(line.slice(25, 29));
            const fix = legFix(line, '');
            if (!route || !Number.isFinite(seq)) continue;
            const key = `${line.slice(1, 4)}|${route}`;
            if (!airwayRows.has(key)) airwayRows.set(key, []);
            airwayRows.get(key).push([seq, fix, line[40] === 'E']);
        } else if (section === 'P ' && (line[12] === 'D' || line[12] === 'E')) {
            const airport = line.slice(6, 10).trim();
            const name = line.slice(13, 19).trim();
            const routeType = line[19];
            const transition = line.slice(20, 25).trim();
            const seq = Number(line.slice(26, 29));
            if (!airport || !name || !Number.isFinite(seq)) continue;
            const isSid = line[12] === 'D';
            let part = null;
            if (isSid ? SID_COMMON.has(routeType) : STAR_COMMON.has(routeType)) part = 'c';
            else if (transition && (isSid ? SID_ENROUTE.has(routeType) : STAR_ENROUTE.has(routeType))) part = `t|${transition}`;
            if (!part) continue;   // runway transitions: the runway in use is not known
            const fix = legFix(line, airport);
            if (!fix) continue;
            const byAirport = procRows[isSid ? 'sids' : 'stars'][airport] || (procRows[isSid ? 'sids' : 'stars'][airport] = {});
            const proc = byAirport[name] || (byAirport[name] = {});
            (proc[part] || (proc[part] = [])).push([seq, fix]);
        }
    }

    const sameFix = (a, b) => a && b && a[0] === b[0] && Math.abs(a[1] - b[1]) < 0.001 && Math.abs(a[2] - b[2]) < 0.001;
    const ordered = rows => {
        const out = [];
        for (const [, fix] of rows.sort((a, b) => a[0] - b[0])) {
            if (!sameFix(out[out.length - 1], fix)) out.push(fix);
        }
        return out;
    };

    // Airways come in segments (an end-of-airway mark, or another customer area); segments that
    // meet at a fix are joined so a route can follow the airway across the join.
    const airways = {};
    const addSegment = (name, segment) => {
        const list = airways[name] || (airways[name] = []);
        const before = list.find(s => sameFix(s[s.length - 1], segment[0]));
        if (before) { before.push(...segment.slice(1)); return; }
        const after = list.find(s => sameFix(segment[segment.length - 1], s[0]));
        if (after) { after.splice(0, 1, ...segment); return; }
        list.push(segment);
    };
    for (const [key, rows] of airwayRows) {
        const name = key.split('|')[1];
        let segment = [];
        const flush = () => { if (segment.length >= 2) addSegment(name, segment); segment = []; };
        for (const [, fix, ends] of rows.sort((a, b) => a[0] - b[0])) {
            if (fix && !sameFix(segment[segment.length - 1], fix)) segment.push(fix);
            if (ends) flush();
        }
        flush();
    }

    const procedures = { sids: {}, stars: {} };
    let procCount = 0;
    for (const kind of ['sids', 'stars']) {
        for (const [airport, byName] of Object.entries(procRows[kind])) {
            for (const [name, parts] of Object.entries(byName)) {
                const proc = {};
                for (const [part, rows] of Object.entries(parts)) {
                    const points = ordered(rows);
                    if (!points.length) continue;
                    if (part === 'c') proc.c = points;
                    else (proc.t || (proc.t = {}))[part.slice(2)] = points;
                }
                if (!proc.c && !proc.t) continue;
                (procedures[kind][airport] || (procedures[kind][airport] = {}))[name] = proc;
                procCount++;
            }
        }
    }

    return {
        version: NAVDB_VERSION,
        source: { cycle, created, page: CIFP_PAGE },
        counts: {
            names: Object.keys(fixes).length,
            airports: Object.keys(airports).length,
            airways: Object.keys(airways).length,
            procedures: procCount,
        },
        fixes,
        airports,
        alias,
        airways,
        sids: procedures.sids,
        stars: procedures.stars,
    };
}

/** Reads FAACIFP18 out of a CIFP zip and indexes it. */
function buildNavDb(zipFile) {
    const db = parseCifp(readZipEntry(zipFile, 'FAACIFP18').toString('latin1'));
    const effective = cifpEffective(zipFile);
    db.source.zip = path.basename(zipFile);
    db.source.effective = effective ? effective.toISOString() : null;
    db.builtAt = new Date().toISOString();
    return db;
}

function writeJsonAtomic(file, value) {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    const tmp = `${file}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(value));
    fs.renameSync(tmp, file);
}

/** One line about the index in use, for logs. */
function describeNavDb(db) {
    if (!db) return 'no CIFP nav data';
    const s = db.source || {};
    const c = db.counts || {};
    return `FAA CIFP cycle ${s.cycle || '?'} (${s.zip || 'unknown zip'}, effective ${s.effective ? s.effective.slice(0, 10) : '?'}): `
        + `${c.names} fixes and navaids, ${c.airports} airports, ${c.airways} airways, ${c.procedures} SIDs and STARs`;
}

/**
 * Keeps the index for the CIFP cycle in effect: loads runtime/nas-navdb.json when it was built
 * from that cycle's zip, otherwise builds it from the zip (a second or two) and saves it.
 * get() answers from memory; refresh() also switches cycles when a newer one has taken effect.
 */
function createNavDbLoader({ zipDir = DEFAULT_ZIP_DIR, file = DEFAULT_DB_FILE, log: logOption, recheckMs = 60000 } = {}) {
    let log = logOption || (() => {});
    let current = null;
    let lastCheck = 0;
    let lastError = null;

    function refresh(now = Date.now()) {
        lastCheck = now;
        const pick = selectCifpZip(zipDir, now);
        if (current && (!pick || current.source.zip === pick.name)) return current;
        try {
            if (fs.existsSync(file)) {
                const saved = JSON.parse(fs.readFileSync(file, 'utf8'));
                if (saved.version === NAVDB_VERSION && (!pick || saved.source?.zip === pick.name)) {
                    current = saved;
                    return current;
                }
            }
            if (!pick) return current;
            const built = buildNavDb(pick.file);
            writeJsonAtomic(file, built);
            current = built;
            lastError = null;
            log(`Built ${path.relative(path.join(__dirname, '..'), file)} from ${describeNavDb(built)}${pick.upcoming ? ' (not in effect yet: no earlier cycle in tools/)' : ''}`);
        } catch (error) {
            if (error.message !== lastError) log(`CIFP nav data unavailable: ${error.message}`);
            lastError = error.message;
        }
        return current;
    }

    return {
        get(now = Date.now()) {
            if (current) return current;
            return now - lastCheck >= recheckMs ? refresh(now) : null;
        },
        refresh,
        setLog(fn) { log = fn || (() => {}); },
        file,
        zipDir,
    };
}

/**
 * A CIFP loader with worldwide data under it (lib/world-navdb.js, from Little Navmap): get()
 * returns the merged index, rebuilt only when either side changes.
 */
function withWorldFallback(cifpLoader, worldLoader) {
    let cache = { cifp: undefined, world: undefined, merged: null };
    const { mergeNavDbs } = require('./world-navdb');
    return {
        ...cifpLoader,
        get(now = Date.now()) {
            const cifp = cifpLoader.get(now);
            const world = worldLoader.get(now);
            if (cifp !== cache.cifp || world !== cache.world) cache = { cifp, world, merged: mergeNavDbs(cifp, world) };
            return cache.merged;
        },
        setLog(fn) { cifpLoader.setLog(fn); worldLoader.setLog(fn); },
        world: worldLoader,
    };
}

let sharedLoader = null;
/**
 * The dashboard's loader: tools/CIFP_YYMMDD.zip -> runtime/nas-navdb.json, with the Little Navmap
 * world index (runtime/world-navdb.json) under it when that database exists (options.world: false
 * turns it off).
 */
function defaultNavDb(options = {}) {
    if (!sharedLoader) {
        const cifp = createNavDbLoader(options);
        sharedLoader = options.world === false ? cifp
            : withWorldFallback(cifp, require('./world-navdb').createWorldNavDbLoader({ log: options.log }));
    } else if (options.log) sharedLoader.setLog(options.log);
    return sharedLoader;
}

module.exports = {
    CIFP_PAGE,
    NAVDB_VERSION,
    readZipEntry,
    cifpEffective,
    selectCifpZip,
    arincLatLon,
    arincVariation,
    parseCifp,
    buildNavDb,
    describeNavDb,
    createNavDbLoader,
    withWorldFallback,
    defaultNavDb,
};
