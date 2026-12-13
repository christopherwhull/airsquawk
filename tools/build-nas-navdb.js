#!/usr/bin/env node
/**
 * Builds runtime/nas-navdb.json, the FAA CIFP fix, airway and SID/STAR index that expands FDPS
 * NAS route text into waypoints (lib/nas-navdb.js, lib/nas-route.js), and tries routes against it.
 *
 * Download the CIFP zip by hand from
 *   https://www.faa.gov/air_traffic/flight_info/aeronav/digital_products/cifp/
 * (the FAA asks you to accept its Customer Agreement) and save it in tools/ as CIFP_YYMMDD.zip.
 * The dashboard builds the index itself when it needs one; this tool is for building it ahead of
 * time, checking which cycle is in use, and testing route expansion.
 *
 *   node tools/build-nas-navdb.js                       build from the cycle in effect
 *   node tools/build-nas-navdb.js --zip path/CIFP_261126.zip --out runtime/nas-navdb.json
 *   node tools/build-nas-navdb.js --route "KSLC.RUGGD3.PERTY..KAMPR.LONGZ4.KDEN/0058"
 *   node tools/build-nas-navdb.js --check               which cycle would be used, no build
 */

const fs = require('fs');
const path = require('path');
const { CIFP_PAGE, selectCifpZip, buildNavDb, describeNavDb, createNavDbLoader } = require('../lib/nas-navdb');
const { expandNasRoute } = require('../lib/nas-route');

const ROOT = path.join(__dirname, '..');

function parseArgs(argv) {
    const args = { zip: null, out: path.join(ROOT, 'runtime', 'nas-navdb.json'), routes: [], check: false, dep: null, arr: null };
    for (let i = 0; i < argv.length; i++) {
        const a = argv[i];
        const value = () => {
            if (i + 1 >= argv.length) throw new Error(`${a} needs a value`);
            return argv[++i];
        };
        if (a === '--zip') args.zip = path.resolve(value());
        else if (a === '--out') args.out = path.resolve(value());
        else if (a === '--route') args.routes.push(value());
        else if (a === '--dep') args.dep = value();
        else if (a === '--arr') args.arr = value();
        else if (a === '--check') args.check = true;
        else if (a === '--help' || a === '-h') args.help = true;
        else throw new Error(`unknown option ${a}`);
    }
    return args;
}

function printRoute(db, route, dep, arr) {
    const r = expandNasRoute(route, db, { departure: dep, arrival: arr });
    console.log(`\n${route}`);
    console.log(`  ${r.dep || '?'} -> ${r.dst || '?'}${r.sid ? `  SID ${r.sid}` : ''}${r.star ? `  STAR ${r.star}` : ''}`);
    const show = (label, list) => {
        if (list.length) console.log(`  ${label.padEnd(8)} ${list.map(w => `${w.id}(${w.lat.toFixed(3)},${w.lon.toFixed(3)})`).join(' ')}`);
    };
    show('SID', r.sid_waypoints);
    show('en route', r.waypoints);
    show('STAR', r.star_waypoints);
    if (r.unresolved.length) console.log(`  unresolved: ${r.unresolved.join(' ')}`);
}

function main() {
    let args;
    try {
        args = parseArgs(process.argv.slice(2));
    } catch (error) {
        console.error(error.message);
        process.exit(1);
    }
    if (args.help) {
        console.log(fs.readFileSync(__filename, 'utf8').split('*/')[0].replace(/^#!.*\n\/\*\*\n?/, '').replace(/^ \* ?/gm, ''));
        return;
    }

    const pick = args.zip ? { name: path.basename(args.zip), file: args.zip } : selectCifpZip(path.join(ROOT, 'tools'));
    if (!pick || !fs.existsSync(pick.file)) {
        console.error(`No CIFP zip${args.zip ? ` at ${args.zip}` : ' (CIFP_YYMMDD.zip) in tools/'}.`);
        console.error(`Download the current cycle from ${CIFP_PAGE} and save it in tools/.`);
        process.exit(1);
    }
    if (args.check) {
        console.log(`Would use ${pick.name}${pick.effective ? `, effective ${pick.effective}` : ''}${pick.upcoming ? ' (not in effect yet)' : ''}`);
        return;
    }

    let db;
    if (args.routes.length && !args.zip) {
        // Route tests: reuse the saved index when it matches the cycle in effect
        db = createNavDbLoader({ file: args.out, log: m => console.log(m) }).refresh();
    } else {
        const started = Date.now();
        db = buildNavDb(pick.file);
        fs.mkdirSync(path.dirname(args.out), { recursive: true });
        fs.writeFileSync(`${args.out}.tmp`, JSON.stringify(db));
        fs.renameSync(`${args.out}.tmp`, args.out);
        console.log(`Built ${path.relative(ROOT, args.out)} in ${Date.now() - started} ms (${(fs.statSync(args.out).size / 1048576).toFixed(1)} MB)`);
    }
    if (!db) {
        console.error('No nav data could be loaded.');
        process.exit(1);
    }
    console.log(describeNavDb(db));
    if (pick.upcoming) console.log(`Note: ${pick.name} is not in effect yet and there is no earlier cycle in tools/.`);
    for (const route of args.routes) printRoute(db, route, args.dep, args.arr);
}

if (require.main === module) main();

module.exports = { parseArgs };
