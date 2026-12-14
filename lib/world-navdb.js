/**
 * Worldwide fixes, navaids, airports and airways from a Little Navmap scenery database, as a
 * fallback behind the FAA CIFP index (lib/nas-navdb.js) when expanding FDPS routes: the CIFP covers
 * the US, so oceanic and foreign legs ('...5630N/02000W..SUNOT..ETILO...UL601...OMAA') would
 * otherwise be left unplaced.
 *
 * Getting the data: in Little Navmap, Scenery Library > Load Scenery Library for MSFS. It writes
 * %APPDATA%\ABarthel\little_navmap_db\little_navmap_msfs.sqlite (override with LNM_NAVDB). The
 * index built from it goes to runtime/world-navdb.json and is rebuilt when the database changes.
 * Both come from the simulator's licensed nav data: keep them local, never commit them.
 *
 * The index has the CIFP index's shape (fixes, airports, airways), so mergeNavDbs() can put it
 * under the CIFP one: CIFP entries come first and win, world entries fill the gaps (fixes,
 * airports, airways, and SIDs and STARs by airport and name).
 */

const fs = require('fs');
const path = require('path');

const WORLD_NAVDB_VERSION = 2;   // 2: SIDs and STARs
const DEFAULT_SQLITE = process.env.LNM_NAVDB
    || path.join(process.env.APPDATA || path.join(require('os').homedir(), '.config'), 'ABarthel', 'little_navmap_db', 'little_navmap_msfs.sqlite');
const DEFAULT_WORLD_FILE = path.join(__dirname, '..', 'runtime', 'world-navdb.json');
const round5 = v => Math.round(v * 1e5) / 1e5;

/** Builds the index from a Little Navmap database (node:sqlite, read only). */
function buildWorldNavDb(sqliteFile) {
    // node:sqlite is built in from Node 22.5; quiet its one-time experimental warning
    const emit = process.emitWarning;
    process.emitWarning = (w, ...rest) => (String(w).includes('SQLite') ? undefined : emit.call(process, w, ...rest));
    let DatabaseSync;
    try { ({ DatabaseSync } = require('node:sqlite')); } finally { process.emitWarning = emit; }
    const db = new DatabaseSync(sqliteFile, { readOnly: true });
    try {
        const fixes = {};
        const addName = (name, lat, lon, kind, declination) => {
            if (!name || !Number.isFinite(lat) || !Number.isFinite(lon)) return;
            lat = round5(lat); lon = round5(lon);
            const list = fixes[name] || (fixes[name] = []);
            if (list.some(c => Math.abs(c[0] - lat) < 0.001 && Math.abs(c[1] - lon) < 0.001)) return;
            list.push(declination != null ? [lat, lon, kind, declination] : [lat, lon, kind]);
        };
        for (const r of db.prepare('select ident, laty, lonx, mag_var from vor where dme_only = 0 or dme_only is null').all()) addName(r.ident, r.laty, r.lonx, 'V', r.mag_var);
        for (const r of db.prepare('select ident, laty, lonx from ndb').all()) addName(r.ident, r.laty, r.lonx, 'N');
        // waypoint ids for airways; VFR reporting points are not IFR route fixes
        const byId = new Map();
        for (const r of db.prepare("select waypoint_id, ident, type, laty, lonx from waypoint where type <> 'VFR'").all()) {
            byId.set(r.waypoint_id, [r.ident, round5(r.laty), round5(r.lonx)]);
            addName(r.ident, r.laty, r.lonx, r.type === 'V' ? 'V' : r.type === 'N' ? 'N' : 'W');
        }

        const airports = {};
        for (const r of db.prepare('select ident, laty, lonx from airport').all()) {
            if (r.ident && !airports[r.ident]) airports[r.ident] = [round5(r.laty), round5(r.lonx)];
        }

        // Airways: each (name, fragment) is a chain of from -> to segments in sequence order.
        const airways = {};
        let current = null;
        const flush = () => { if (current && current.points.length >= 2) (airways[current.name] || (airways[current.name] = [])).push(current.points); };
        const rows = db.prepare('select airway_name, airway_fragment_no, from_waypoint_id, to_waypoint_id from airway order by airway_name, airway_fragment_no, sequence_no').all();
        for (const r of rows) {
            const key = `${r.airway_name}|${r.airway_fragment_no}`;
            if (!current || current.key !== key) { flush(); current = { key, name: r.airway_name, points: [] }; }
            const from = byId.get(r.from_waypoint_id);
            const to = byId.get(r.to_waypoint_id);
            const last = current.points[current.points.length - 1];
            if (from && (!last || last[0] !== from[0])) current.points.push(from);
            if (to) current.points.push(to);
        }
        flush();

        const { sids, stars, count: procedures } = readProcedures(db, airports);

        const meta = Object.fromEntries(Object.entries(db.prepare('select * from metadata').get() || {}));
        return {
            version: WORLD_NAVDB_VERSION,
            source: { kind: 'littlenavmap', file: path.basename(sqliteFile), dataSource: meta.data_source || null,
                airac: meta.airac_cycle || null, loadedAt: meta.last_load_timestamp || null },
            counts: { names: Object.keys(fixes).length, airports: Object.keys(airports).length, airways: Object.keys(airways).length, procedures },
            fixes,
            airports,
            alias: {},
            airways,
            sids,
            stars,
            builtAt: new Date().toISOString(),
        };
    } finally {
        db.close();
    }
}

/**
 * SIDs and STARs in the CIFP index's shape: sids|stars[airport][name] = { c: common points,
 * t: { transition fix: points } }, points being [ident, lat, lon].
 *
 * In an MSFS database a SID or STAR is one approach row per runway (suffix D or A), its name in
 * fix_ident and the runway in arinc_name; legs carry fix ident and region but no position, so
 * fixes are looked up (the copy nearest the airport). The common route is what every runway
 * variant shares: for a SID the legs all variants end with, for a STAR the legs they all start
 * with (the CIFP index leaves runway transitions out too). En route transitions are keyed by
 * their transition fix.
 */
function readProcedures(db, airports) {
    const places = new Map();   // 'IDENT|REGION' -> [[lat, lon], ...]
    const addPlace = (ident, region, lat, lon) => {
        if (!ident || !Number.isFinite(lat) || !Number.isFinite(lon)) return;
        const key = `${ident}|${region || ''}`;
        const list = places.get(key) || (places.set(key, []), places.get(key));
        list.push([round5(lat), round5(lon)]);
    };
    for (const r of db.prepare("select ident, region, laty, lonx from waypoint where type <> 'VFR'").all()) addPlace(r.ident, r.region, r.laty, r.lonx);
    for (const r of db.prepare('select ident, region, laty, lonx from vor').all()) addPlace(r.ident, r.region, r.laty, r.lonx);
    for (const r of db.prepare('select ident, region, laty, lonx from ndb').all()) addPlace(r.ident, r.region, r.laty, r.lonx);

    const near = (list, ap) => {
        if (!list || !list.length) return null;
        if (list.length === 1 || !ap) return list[0];
        let best = list[0], bestD = Infinity;
        for (const p of list) { const d = (p[0] - ap[0]) ** 2 + ((p[1] - ap[1]) * Math.cos(ap[0] * Math.PI / 180)) ** 2; if (d < bestD) { best = p; bestD = d; } }
        return best;
    };
    const point = (leg, ap) => {
        if (!leg.fix_ident) return null;   // legs to an altitude, intercept, heading...: no fix
        const ll = Number.isFinite(leg.fix_laty) && Number.isFinite(leg.fix_lonx) ? [round5(leg.fix_laty), round5(leg.fix_lonx)]
            : near(places.get(`${leg.fix_ident}|${leg.fix_region || ''}`), ap) || near(places.get(`${leg.fix_ident}|`), ap);
        return ll ? [leg.fix_ident, ll[0], ll[1]] : null;
    };
    const chain = (legs, ap) => {
        const out = [];
        for (const leg of legs) {
            const p = point(leg, ap);
            if (p && !(out.length && out[out.length - 1][0] === p[0])) out.push(p);
        }
        return out;
    };

    const legsOf = new Map();
    for (const l of db.prepare("select l.approach_id, l.fix_ident, l.fix_region, l.fix_laty, l.fix_lonx from approach_leg l join approach a on a.approach_id = l.approach_id where a.suffix in ('D', 'A') and l.is_missed = 0 order by l.approach_leg_id").all()) {
        (legsOf.get(l.approach_id) || (legsOf.set(l.approach_id, []), legsOf.get(l.approach_id))).push(l);
    }
    const transOf = new Map();
    for (const t of db.prepare("select t.transition_id, t.approach_id, t.fix_ident from transition t join approach a on a.approach_id = t.approach_id where a.suffix in ('D', 'A')").all()) {
        (transOf.get(t.approach_id) || (transOf.set(t.approach_id, []), transOf.get(t.approach_id))).push(t);
    }
    const tlegsOf = new Map();
    for (const l of db.prepare("select l.transition_id, l.fix_ident, l.fix_region, l.fix_laty, l.fix_lonx from transition_leg l join transition t on t.transition_id = l.transition_id join approach a on a.approach_id = t.approach_id where a.suffix in ('D', 'A') order by l.transition_leg_id").all()) {
        (tlegsOf.get(l.transition_id) || (tlegsOf.set(l.transition_id, []), tlegsOf.get(l.transition_id))).push(l);
    }

    // group runway variants: airport|D|name
    const groups = new Map();
    for (const a of db.prepare("select approach_id, airport_ident, suffix, fix_ident from approach where suffix in ('D', 'A') and fix_ident is not null").all()) {
        const key = `${a.airport_ident}|${a.suffix}|${a.fix_ident}`;
        (groups.get(key) || (groups.set(key, []), groups.get(key))).push(a.approach_id);
    }

    const sids = {}, stars = {};
    let count = 0;
    for (const [key, ids] of groups) {
        const [airport, suffix, name] = key.split('|');
        const ap = airports[airport];
        const isSid = suffix === 'D';
        const variants = ids.map(id => chain(legsOf.get(id) || [], ap)).filter(v => v.length);
        let common = variants[0] || [];
        for (const v of variants.slice(1)) {
            // SIDs share their ends, STARs their starts
            const a = isSid ? [...common].reverse() : common, b = isSid ? [...v].reverse() : v;
            let n = 0;
            while (n < a.length && n < b.length && a[n][0] === b[n][0]) n++;
            const shared = a.slice(0, n);
            common = isSid ? shared.reverse() : shared;
        }
        if (!common.length && variants.length) common = isSid ? variants[0].slice(-1) : variants[0].slice(0, 1);
        const t = {};
        for (const id of ids) {
            for (const tr of transOf.get(id) || []) {
                if (!tr.fix_ident || t[tr.fix_ident]) continue;
                const pts = chain(tlegsOf.get(tr.transition_id) || [], ap);
                if (pts.length) t[tr.fix_ident] = pts;
            }
        }
        if (!common.length && !Object.keys(t).length) continue;
        const proc = {};
        if (common.length) proc.c = common;
        if (Object.keys(t).length) proc.t = t;
        const byAirport = (isSid ? sids : stars)[airport] || ((isSid ? sids : stars)[airport] = {});
        byAirport[name] = proc;
        count++;
    }
    return { sids, stars, count };
}

/**
 * The CIFP index with world data under it: a name keeps its CIFP places and gains the world's
 * other places (the route expander picks the one nearest the route); airports and airways the
 * CIFP lacks are added, and world segments of an airway name the CIFP also has are added when
 * they share no fix with the CIFP's (the same name is reused in other regions).
 */
function mergeNavDbs(cifp, world) {
    if (!world) return cifp;
    if (!cifp) return world;
    const fixes = { ...cifp.fixes };
    for (const [name, places] of Object.entries(world.fixes)) {
        const have = fixes[name];
        if (!have) { fixes[name] = places; continue; }
        const extra = places.filter(w => !have.some(c => Math.abs(c[0] - w[0]) < 0.02 && Math.abs(c[1] - w[1]) < 0.02));
        if (extra.length) fixes[name] = [...have, ...extra];
    }
    const airports = { ...world.airports, ...cifp.airports };
    const airways = { ...cifp.airways };
    for (const [name, segments] of Object.entries(world.airways)) {
        const have = airways[name];
        if (!have) { airways[name] = segments; continue; }
        const used = new Set(have.flat().map(p => p[0]));
        const extra = segments.filter(s => !s.some(p => used.has(p[0])));
        if (extra.length) airways[name] = [...have, ...extra];
    }
    const procs = kind => {
        const out = { ...(cifp[kind] || {}) };
        for (const [airport, byName] of Object.entries(world[kind] || {})) {
            out[airport] = out[airport] ? { ...byName, ...out[airport] } : byName;
        }
        return out;
    };
    return {
        ...cifp,
        fixes,
        airports,
        airways,
        sids: procs('sids'),
        stars: procs('stars'),
        world: { ...world.source, counts: world.counts },
    };
}

function writeJsonAtomic(file, value) {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    const tmp = `${file}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(value));
    fs.renameSync(tmp, file);
}

/**
 * Keeps the world index for the Little Navmap database: loads runtime/world-navdb.json when it
 * was built from the database as it is now, otherwise builds and saves it. get() answers from
 * memory and rechecks the database's modification time at most every recheckMs.
 */
function createWorldNavDbLoader({ sqliteFile = DEFAULT_SQLITE, file = DEFAULT_WORLD_FILE, log: logOption, recheckMs = 600000 } = {}) {
    let log = logOption || (() => {});
    let current = null;
    let currentStamp = null;
    let lastCheck = 0;
    let lastError = null;

    function refresh(now = Date.now()) {
        lastCheck = now;
        let stat;
        try { stat = fs.statSync(sqliteFile); } catch { return current; }   // no Little Navmap database: no fallback
        const stamp = `${stat.size}|${stat.mtimeMs}`;
        if (current && currentStamp === stamp) return current;
        try {
            if (fs.existsSync(file)) {
                const saved = JSON.parse(fs.readFileSync(file, 'utf8'));
                if (saved.version === WORLD_NAVDB_VERSION && saved.source?.stamp === stamp) {
                    current = saved; currentStamp = stamp;
                    return current;
                }
            }
            const built = buildWorldNavDb(sqliteFile);
            built.source.stamp = stamp;
            writeJsonAtomic(file, built);
            current = built; currentStamp = stamp; lastError = null;
            log(`Built ${path.relative(path.join(__dirname, '..'), file)} from Little Navmap ${built.source.file}: `
                + `${built.counts.names} fixes and navaids, ${built.counts.airports} airports, ${built.counts.airways} airways, ${built.counts.procedures} SIDs and STARs`);
        } catch (error) {
            if (error.message !== lastError) log(`World nav data unavailable: ${error.message}`);
            lastError = error.message;
        }
        return current;
    }

    return {
        get(now = Date.now()) {
            return now - lastCheck >= recheckMs ? refresh(now) : current;
        },
        refresh,
        setLog(fn) { log = fn || (() => {}); },
        sqliteFile,
        file,
    };
}

module.exports = { WORLD_NAVDB_VERSION, DEFAULT_SQLITE, buildWorldNavDb, mergeNavDbs, createWorldNavDbLoader };
