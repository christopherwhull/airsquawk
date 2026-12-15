#!/usr/bin/env node
/**
 * Cleans up logs and leftover run output. Dry run by default: lists what it would do.
 *
 *   node tools/clean-logs.js              # show the plan
 *   node tools/clean-logs.js --apply      # do it
 *   options: --days N    keep dated logs and harness runs from the last N days (default 7)
 *            --max-mb N  trim growing logs to their newest N MB (default 5)
 *
 * What it touches:
 *   - dated logs (runtime/logs/access-YYYY-MM-DD.log, runtime/geotiff-*-YYYY-MM-DD.log):
 *     deleted when older than --days; today's is never touched
 *   - growing logs (dashboard.log, geotiff.log, tile-proxy.log, startup-bucket-compare.log,
 *     runtime/access.log): trimmed to their newest --max-mb, at a line boundary
 *   - simulator logs (tools/landings|incidents|events.ndjson): trimmed to the newest lines the
 *     simulator reloads at startup (20,000 / 5,000 / 50,000), so nothing it uses is lost
 *   - leftover atomic-write temp files (runtime/*.tmp) not written for an hour
 *   - FDPS harness runs (runtime/fdps-harness/run-*) older than --days
 * Never touched: the FDPS message log (the relay rotates it itself), flight plan and track
 * snapshots, sim_state backups, and anything tracked by git.
 */

const fs = require('fs');
const path = require('path');
const { execFileSync } = require('child_process');

const ROOT = path.join(__dirname, '..');
const args = process.argv.slice(2);
const opt = (name, dflt) => { const i = args.indexOf(name); return i >= 0 && args[i + 1] != null ? Number(args[i + 1]) : dflt; };
const APPLY = args.includes('--apply');
const DAYS = opt('--days', 7);
const MAX_BYTES = opt('--max-mb', 5) * 1024 * 1024;
if (!(DAYS >= 0) || !(MAX_BYTES > 0)) { console.error('--days must be >= 0 and --max-mb > 0'); process.exit(2); }

const DAY_MS = 86400000;
const now = Date.now();
const today = new Date().toISOString().slice(0, 10);
const cutoffDate = new Date(now - DAYS * DAY_MS).toISOString().slice(0, 10);

let tracked = new Set();
try { tracked = new Set(execFileSync('git', ['ls-files'], { cwd: ROOT, encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] }).split('\n').filter(Boolean)); } catch { /* not a git checkout */ }
const rel = f => path.relative(ROOT, f).split(path.sep).join('/');
const isTracked = f => tracked.has(rel(f));
const mb = b => `${(b / 1048576).toFixed(1)} MB`;
const stat = f => { try { return fs.statSync(f); } catch { return null; } };
const list = dir => { try { return fs.readdirSync(path.join(ROOT, dir)).map(n => path.join(ROOT, dir, n)); } catch { return []; } };

const actions = [];   // { file, what, saves, run }

// Dated logs
for (const f of [...list('runtime/logs'), ...list('runtime')]) {
    const m = /^(access|geotiff-[a-z]+)-(\d{4}-\d{2}-\d{2})\.log$/.exec(path.basename(f));
    if (!m || m[2] === today || m[2] >= cutoffDate || isTracked(f)) continue;
    const s = stat(f);
    if (s && s.isFile()) actions.push({ file: f, what: `delete (dated ${m[2]})`, saves: s.size, run: () => fs.unlinkSync(f) });
}

// Keeps the tail of a file: the newest maxBytes, or the newest maxLines, starting at a line.
function trimTail(file, { maxBytes, maxLines }) {
    const s = stat(file);
    if (!s) return null;
    let start;
    if (maxLines) {
        const buf = fs.readFileSync(file);
        let lines = 0;
        start = 0;
        for (let i = buf.length - 2; i >= 0; i--) {   // skip a final newline
            if (buf[i] === 10 && ++lines >= maxLines) { start = i + 1; break; }
        }
    } else {
        if (s.size <= maxBytes) return null;
        const fd = fs.openSync(file, 'r');
        const probe = Buffer.alloc(64 * 1024);
        const from = s.size - maxBytes;
        const n = fs.readSync(fd, probe, 0, probe.length, from);
        fs.closeSync(fd);
        const nl = probe.subarray(0, n).indexOf(10);
        start = nl >= 0 ? from + nl + 1 : from;
    }
    if (!start) return null;
    return {
        saves: start,
        run: () => {
            const fd = fs.openSync(file, 'r');
            const keep = Buffer.alloc(s.size - start);
            fs.readSync(fd, keep, 0, keep.length, start);
            fs.closeSync(fd);
            const tmp = `${file}.trim-tmp`;
            fs.writeFileSync(tmp, keep);
            fs.renameSync(tmp, file);   // fails, and leaves the file whole, if a writer holds it open
        },
    };
}

// Growing logs
for (const name of ['runtime/logs/dashboard.log', 'runtime/logs/geotiff.log', 'tile-proxy.log', 'startup-bucket-compare.log', 'runtime/access.log']) {
    const f = path.join(ROOT, name);
    if (isTracked(f)) continue;
    const t = trimTail(f, { maxBytes: MAX_BYTES });
    if (t) actions.push({ file: f, what: `trim to newest ${mb(MAX_BYTES)}`, ...t });
}

// Simulator logs: keep what piaware-simulator.py reloads (its deque maxlen)
for (const [name, lines] of [['tools/landings.ndjson', 20000], ['tools/incidents.ndjson', 5000], ['tools/events.ndjson', 50000]]) {
    const f = path.join(ROOT, name);
    if (isTracked(f)) continue;
    const t = trimTail(f, { maxLines: lines });
    if (t) actions.push({ file: f, what: `trim to newest ${lines.toLocaleString()} lines`, ...t });
}

// Leftover temp files from atomic writes
for (const f of list('runtime')) {
    if (!f.endsWith('.tmp') || isTracked(f)) continue;
    const s = stat(f);
    if (s && s.isFile() && now - s.mtimeMs > 3600000) actions.push({ file: f, what: 'delete (stale temp file)', saves: s.size, run: () => fs.unlinkSync(f) });
}

// FDPS harness runs
for (const d of list('runtime/fdps-harness')) {
    const m = /^run-(\d{4})(\d{2})(\d{2})T/.exec(path.basename(d));
    if (!m || `${m[1]}-${m[2]}-${m[3]}` >= cutoffDate) continue;
    const s = stat(d);
    if (!s || !s.isDirectory()) continue;
    let size = 0;
    for (const f of fs.readdirSync(d)) size += stat(path.join(d, f))?.size || 0;
    actions.push({ file: d, what: 'delete harness run', saves: size, run: () => fs.rmSync(d, { recursive: true }) });
}

if (!actions.length) {
    console.log(`Nothing to clean (dated logs and runs kept for ${DAYS} days, growing logs up to ${mb(MAX_BYTES)}).`);
    process.exit(0);
}
let total = 0, failed = 0;
for (const a of actions) {
    let note = '';
    if (APPLY) {
        try { a.run(); } catch (e) { note = `  FAILED: ${e.message}`; failed++; }
    }
    if (!note) total += a.saves;
    console.log(`${APPLY ? (note ? '!' : '✓') : '-'} ${rel(a.file).padEnd(48)} ${a.what.padEnd(32)} ${mb(a.saves).padStart(9)}${note}`);
}
console.log(APPLY
    ? `\nFreed ${mb(total)}${failed ? `; ${failed} failed (a running process may hold the file: stop it and run again)` : ''}.`
    : `\nWould free ${mb(total)}. Run with --apply to do it.`);
process.exitCode = failed ? 1 : 0;
