#!/usr/bin/env node
/**
 * Independent FAA SWIM FDPS queue harness.
 *
 * Connects to one SWIM FDPS (SFDPS) queue with its own credentials and reports what arrives,
 * including the callsigns and flight plans in FIXM flight messages (flightplans.json).
 * It is separate from the dashboard: server.js never starts it, it reads FDPS_HARNESS_*
 * settings (not the relay's FDPS_*), and it writes only to its own output folder.
 *
 *   npm run fdps:harness -- [options]
 *
 *   --duration <s>         stop this many seconds after start (default 0: run until Ctrl+C)
 *   --max <n>              stop after this many messages (default 0: no limit)
 *   --save <mode>          sample (default): keep the first --sample-per-type messages of each message type
 *                          all: keep every message, in files rotated at --rotate-mb
 *                          none: keep nothing but the counts
 *   --sample-per-type <n>  default 25
 *   --rotate-mb <n>        default 100
 *   --stats-every <s>      progress line interval, 0 for none (default 10)
 *   --out <dir>            default runtime/fdps-harness (each run gets its own run-<time> folder)
 *   --verbose              Solace client INFO logging
 *
 * Settings, from the environment or .env:
 *   FDPS_HARNESS_USERNAME, FDPS_HARNESS_PASSWORD, FDPS_HARNESS_QUEUE (required)
 *   FDPS_HARNESS_URL (default tcps://ems4.swim.faa.gov:55443), FDPS_HARNESS_VPN (default FDPS),
 *   FDPS_HARNESS_SSL_VALIDATE_CERTIFICATE (default true)
 *
 * Exit codes: 0 messages received, 1 bad options or settings, 2 broker connection or queue bind
 * failed, 3 finished without receiving a message.
 */

'use strict';

const fs = require('fs');
const path = require('path');
const { parseFdpsPayload } = require('../lib/fdps-parser');
const { FlightPlanStore } = require('../lib/fdps-flightplans');
const { decodePayload, userProperties, destinationName, messageLabels } = require('../lib/fdps-message');

const ROOT = path.resolve(__dirname, '..');

const EXIT = { OK: 0, CONFIG: 1, CONNECT: 2, NO_MESSAGES: 3 };

const DEFAULTS = {
    duration: 0,
    max: 0,
    save: 'sample',
    samplePerType: 25,
    rotateMb: 100,
    statsEvery: 10,
    out: path.join('runtime', 'fdps-harness'),
    verbose: false,
    help: false,
};

const NUMERIC_OPTIONS = {
    '--duration': 'duration',
    '--max': 'max',
    '--sample-per-type': 'samplePerType',
    '--rotate-mb': 'rotateMb',
    '--stats-every': 'statsEvery',
};

function usage() {
    console.log([
        'Usage: npm run fdps:harness -- [options]',
        '  --duration <s>         stop this many seconds after start (default 0: until Ctrl+C)',
        '  --max <n>              stop after this many messages (default 0: no limit)',
        '  --save <mode>          sample (default) | all | none',
        '  --sample-per-type <n>  messages kept per message type in sample mode (default 25)',
        '  --rotate-mb <n>        file size limit in all mode (default 100)',
        '  --stats-every <s>      progress line interval, 0 for none (default 10)',
        '  --out <dir>            output folder (default runtime/fdps-harness)',
        '  --verbose              Solace client INFO logging',
        'Reads FDPS_HARNESS_USERNAME, FDPS_HARNESS_PASSWORD and FDPS_HARNESS_QUEUE from the environment or .env.',
    ].join('\n'));
}

function parseArgs(argv) {
    const options = { ...DEFAULTS };
    for (let i = 0; i < argv.length; i++) {
        const arg = argv[i];
        const value = argv[i + 1];
        if (arg === '--verbose') {
            options.verbose = true;
        } else if (arg === '--help' || arg === '-h') {
            options.help = true;
        } else if (NUMERIC_OPTIONS[arg]) {
            const number = Number(value);
            if (value === undefined || value === '' || !Number.isFinite(number) || number < 0) {
                throw new Error(`${arg} needs a number of 0 or more`);
            }
            options[NUMERIC_OPTIONS[arg]] = number;
            i++;
        } else if (arg === '--save') {
            if (!['sample', 'all', 'none'].includes(value)) throw new Error('--save must be sample, all or none');
            options.save = value;
            i++;
        } else if (arg === '--out') {
            if (!value) throw new Error('--out needs a folder');
            options.out = value;
            i++;
        } else {
            throw new Error(`Unknown option: ${arg}`);
        }
    }
    if (options.rotateMb <= 0) throw new Error('--rotate-mb must be more than 0');
    return options;
}

function rootElementName(xml) {
    const head = xml.slice(0, 8192).replace(/<!--[\s\S]*?-->/g, '');
    // The first '<' followed by a letter skips the declaration (<?xml), DOCTYPE and CDATA.
    const match = /<([A-Za-z_][\w.-]*:)?([A-Za-z_][\w.-]*)/.exec(head);
    return match ? match[2] : null;
}

// A short label for grouping messages: the XML root element without its namespace prefix,
// or (json), (text) or (empty).
function classify(text) {
    const trimmed = String(text || '').replace(/^﻿/, '').trimStart();
    if (!trimmed) return '(empty)';
    if (trimmed[0] === '{' || trimmed[0] === '[') return '(json)';
    if (trimmed[0] !== '<') return '(text)';
    return rootElementName(trimmed) || '(xml)';
}

class RecordWriter {
    constructor({ dir, mode, samplePerType, rotateBytes }) {
        this.dir = dir;
        this.mode = mode;
        this.samplePerType = samplePerType;
        this.rotateBytes = rotateBytes;
        this.sampleCounts = {};
        this.stream = null;
        this.streamBytes = 0;
        this.fileIndex = 0;
        this.closing = [];
        this.records = 0;
        this.files = [];
    }

    wants(root) {
        if (this.mode === 'all') return true;
        if (this.mode === 'sample') return (this.sampleCounts[root] || 0) < this.samplePerType;
        return false;
    }

    write(root, record) {
        if (!this.wants(root)) return false;
        const line = `${JSON.stringify(record)}\n`;
        const size = Buffer.byteLength(line);
        if (this.mode === 'sample') {
            this.sampleCounts[root] = (this.sampleCounts[root] || 0) + 1;
            if (!this.stream) this.open('samples.ndjson');
        } else if (!this.stream || (this.streamBytes > 0 && this.streamBytes + size > this.rotateBytes)) {
            this.fileIndex++;
            this.open(`messages-${String(this.fileIndex).padStart(3, '0')}.ndjson`);
        }
        this.stream.write(line);
        this.streamBytes += size;
        this.records++;
        return true;
    }

    open(name) {
        this.endStream();
        this.stream = fs.createWriteStream(path.join(this.dir, name), { flags: 'a' });
        this.streamBytes = 0;
        this.files.push(name);
    }

    endStream() {
        if (!this.stream) return;
        const stream = this.stream;
        this.closing.push(new Promise(resolve => stream.end(resolve)));
        this.stream = null;
    }

    close() {
        this.endStream();
        return Promise.all(this.closing);
    }
}

function bump(counter, key, amount = 1) {
    const name = key === null || key === undefined || key === '' ? '(none)' : String(key);
    counter[name] = (counter[name] || 0) + amount;
}

function topEntries(counter, limit) {
    return Object.entries(counter).sort((a, b) => b[1] - a[1]).slice(0, limit);
}

function formatCounts(counter, limit) {
    const entries = topEntries(counter, limit);
    if (!entries.length) return '-';
    const more = Object.keys(counter).length - entries.length;
    return entries.map(([key, count]) => `${key} ${count}`).join(', ') + (more > 0 ? `, +${more} more` : '');
}

function formatBytes(bytes) {
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    if (bytes < 1024 * 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)} MB`;
    return `${(bytes / 1024 / 1024 / 1024).toFixed(2)} GB`;
}

function eventText(event) {
    if (!event) return 'unknown error';
    const text = event.infoStr || event.message || String(event);
    return event.responseCode ? `${text} (response ${event.responseCode})` : text;
}

function log(message) {
    const time = new Date().toISOString().slice(11, 19);
    console.log(`[${time}] ${message}`);
}

function main() {
    let options;
    try {
        options = parseArgs(process.argv.slice(2));
    } catch (error) {
        console.error(error.message);
        usage();
        process.exit(EXIT.CONFIG);
    }
    if (options.help) {
        usage();
        return;
    }

    require('dotenv').config({ path: path.join(ROOT, '.env'), quiet: true });

    const missing = ['FDPS_HARNESS_USERNAME', 'FDPS_HARNESS_PASSWORD', 'FDPS_HARNESS_QUEUE']
        .filter(name => !process.env[name]);
    if (missing.length) {
        console.error(`Missing ${missing.join(', ')}. Set them in the environment or in .env.`);
        process.exit(EXIT.CONFIG);
    }

    const settings = {
        url: process.env.FDPS_HARNESS_URL || 'tcps://ems4.swim.faa.gov:55443',
        vpn: process.env.FDPS_HARNESS_VPN || 'FDPS',
        username: process.env.FDPS_HARNESS_USERNAME,
        queue: process.env.FDPS_HARNESS_QUEUE,
        sslValidateCertificate:
            String(process.env.FDPS_HARNESS_SSL_VALIDATE_CERTIFICATE ?? 'true').toLowerCase() !== 'false',
    };

    const solace = require('solclientjs').debug;
    const factoryProperties = new solace.SolclientFactoryProperties();
    factoryProperties.profile = solace.SolclientFactoryProfiles.version10_5;
    solace.SolclientFactory.init(factoryProperties);
    solace.SolclientFactory.setLogLevel(options.verbose ? solace.LogLevel.INFO : solace.LogLevel.WARN);

    const startedAt = new Date();
    const runName = `run-${startedAt.toISOString().replace(/[-:]/g, '').replace(/\.\d+Z$/, 'Z')}`;
    const runDir = path.resolve(ROOT, options.out, runName);
    fs.mkdirSync(runDir, { recursive: true });

    const writer = new RecordWriter({
        dir: runDir,
        mode: options.save,
        samplePerType: options.samplePerType,
        rotateBytes: options.rotateMb * 1024 * 1024,
    });

    const stats = {
        startedAt: startedAt.toISOString(),
        connectedAt: null,
        boundAt: null,
        firstMessageAt: null,
        lastMessageAt: null,
        endedAt: null,
        total: 0,
        bytes: 0,
        decodedBytes: 0,
        redelivered: 0,
        byKind: {},
        byRoot: {},
        byService: {},
        byMessageType: {},
        byFacility: {},
        flightSources: {},
        flightRecords: 0,
        propertyKeys: {},
        errors: [],
    };

    // Merged per GUFI; the harness keeps every flight seen during the run.
    const flightPlans = new FlightPlanStore({ maxAgeMs: Infinity, finishedAgeMs: Infinity });

    function addError(message) {
        if (stats.errors.length < 50) stats.errors.push({ at: new Date().toISOString(), message });
    }

    function writeFlightPlans() {
        try {
            fs.writeFileSync(path.join(runDir, 'flightplans.json'), `${JSON.stringify(flightPlans.snapshot(), null, 1)}\n`, 'utf8');
        } catch (error) {
            console.error(`Could not write flightplans.json: ${error.message}`);
        }
    }

    function flightPlanCounts() {
        const flights = [...flightPlans.flights.values()];
        return {
            flights: flights.length,
            withCallsign: flights.filter(f => f.callsign).length,
            withRoute: flights.filter(f => f.route).length,
            withAircraftAddress: flights.filter(f => f.aircraftAddress).length,
            withPosition: flights.filter(f => f.position).length,
        };
    }

    function writeStatus(status) {
        const record = { status, run: runName, ...settings, save: options.save, updatedAt: new Date().toISOString(), stats };
        try {
            fs.writeFileSync(path.join(runDir, 'status.json'), `${JSON.stringify(record, null, 2)}\n`, 'utf8');
        } catch (error) {
            console.error(`Could not write status.json: ${error.message}`);
        }
    }

    console.log('FAA SWIM FDPS harness');
    console.log(`  broker  ${settings.url}  (vpn ${settings.vpn}, certificate check ${settings.sslValidateCertificate ? 'on' : 'off'})`);
    console.log(`  user    ${settings.username}`);
    console.log(`  queue   ${settings.queue}`);
    console.log(`  save    ${options.save}  ->  ${runDir}`);
    console.log(`  stop    ${options.duration ? `after ${options.duration} s` : 'on Ctrl+C'}${options.max ? `, or after ${options.max} messages` : ''}`);
    writeStatus('starting');

    let consumer = null;
    let stopping = false;
    let exitCode = EXIT.OK;
    let lastTotal = 0;
    let progressTimer = null;
    let durationTimer = null;

    const session = solace.SolclientFactory.createSession(new solace.SessionProperties({
        url: settings.url,
        vpnName: settings.vpn,
        userName: settings.username,
        password: process.env.FDPS_HARNESS_PASSWORD,
        sslValidateCertificate: settings.sslValidateCertificate,
        connectRetries: 3,
        reconnectRetries: 20,
    }));

    function handleMessage(message) {
        // After a stop, leave messages unacknowledged so the broker keeps them for the next run.
        if (stopping) return;
        try {
            const receivedAt = new Date().toISOString();
            const payload = decodePayload(message, solace.MessageType);
            const root = classify(payload.text);
            const destination = destinationName(message);
            const properties = userProperties(message);
            const labels = messageLabels(properties, destination);
            const parsed = parseFdpsPayload(payload.text);
            const sources = parsed.flights.map(flight => flight.source).filter(Boolean);
            for (const flight of parsed.flights) flightPlans.update(flight, receivedAt);
            stats.flightRecords += parsed.flights.length;
            if (parsed.parseError) addError(`XML parse failed: ${parsed.parseError}`);
            let redelivered = false;
            try { redelivered = Boolean(message.isRedelivered()); } catch (_) { /* not available */ }

            stats.total++;
            stats.bytes += payload.bytes;
            stats.decodedBytes += Buffer.byteLength(payload.text);
            if (redelivered) stats.redelivered++;
            stats.firstMessageAt = stats.firstMessageAt || receivedAt;
            stats.lastMessageAt = receivedAt;
            bump(stats.byKind, payload.compressed ? `${payload.kind}+gzip` : payload.kind);
            bump(stats.byRoot, root);
            bump(stats.byService, labels.service);
            bump(stats.byMessageType, labels.messageType);
            bump(stats.byFacility, labels.facility);
            for (const key of Object.keys(properties)) bump(stats.propertyKeys, key);
            for (const source of sources) bump(stats.flightSources, source);
            if (payload.error) addError(payload.error);

            if (stats.total === 1) {
                log(`first message: ${labels.service || '?'} ${labels.messageType || '?'} from ${labels.facility || '?'}, ${root}, ${payload.kind}${payload.compressed ? ' (gzip)' : ''}, ${formatBytes(payload.bytes)}`);
            }

            const sampleKey = labels.messageType || root;
            if (writer.wants(sampleKey)) {
                writer.write(sampleKey, {
                    receivedAt,
                    ...labels,
                    root,
                    destination,
                    payloadKind: payload.kind,
                    compressed: payload.compressed,
                    bytes: payload.bytes,
                    redelivered,
                    properties,
                    identifiers: parsed.identifiers,
                    flights: parsed.flights,
                    parseError: parsed.parseError || payload.error || null,
                    payload: payload.text,
                });
            }
        } catch (error) {
            addError(`message handling failed: ${error.message}`);
        } finally {
            try { message.acknowledge(); } catch (error) { addError(`acknowledge failed: ${error.message}`); }
        }
        if (options.max && stats.total >= options.max) {
            log(`reached ${options.max} messages`);
            stop(EXIT.OK);
        }
    }

    function bindQueue() {
        // After a reconnect the existing consumer rebinds by itself.
        if (consumer) return;
        consumer = session.createMessageConsumer({
            queueDescriptor: { name: settings.queue, type: solace.QueueType.QUEUE },
            acknowledgeMode: solace.MessageConsumerAcknowledgeMode.CLIENT,
            createIfMissing: false,
        });
        consumer.on(solace.MessageConsumerEventName.UP, () => {
            stats.boundAt = stats.boundAt || new Date().toISOString();
            log('bound to queue; waiting for messages');
            writeStatus('bound');
        });
        consumer.on(solace.MessageConsumerEventName.CONNECT_FAILED_ERROR, event => {
            const text = eventText(event);
            log(`queue bind failed: ${text}`);
            addError(`queue bind failed: ${text}`);
            stop(EXIT.CONNECT);
        });
        consumer.on(solace.MessageConsumerEventName.DOWN_ERROR, event => {
            const text = eventText(event);
            log(`queue consumer error: ${text}`);
            addError(`queue consumer error: ${text}`);
        });
        consumer.on(solace.MessageConsumerEventName.DOWN, () => {
            if (!stopping) log('queue consumer down');
        });
        consumer.on(solace.MessageConsumerEventName.MESSAGE, handleMessage);
        consumer.connect();
    }

    session.on(solace.SessionEventCode.UP_NOTICE, () => {
        stats.connectedAt = new Date().toISOString();
        log('connected to broker');
        writeStatus('connected');
        bindQueue();
    });
    session.on(solace.SessionEventCode.CONNECT_FAILED_ERROR, event => {
        const text = eventText(event);
        log(`broker connection failed: ${text}`);
        addError(`broker connection failed: ${text}`);
        stop(EXIT.CONNECT);
    });
    session.on(solace.SessionEventCode.RECONNECTING_NOTICE, event => {
        log(`connection lost, reconnecting: ${eventText(event)}`);
        writeStatus('reconnecting');
    });
    session.on(solace.SessionEventCode.RECONNECTED_NOTICE, () => {
        log('reconnected');
        writeStatus('connected');
    });
    session.on(solace.SessionEventCode.DISCONNECTED, () => {
        if (stopping) return;
        log('disconnected from broker');
        addError('disconnected from broker');
        stop(EXIT.CONNECT);
    });

    function progress() {
        const added = stats.total - lastTotal;
        lastTotal = stats.total;
        if (!stats.boundAt) {
            log('not bound to the queue yet');
        } else if (stats.total === 0) {
            const waited = Math.round((Date.now() - Date.parse(stats.boundAt)) / 1000);
            log(`no messages yet (bound ${waited} s ago)`);
        } else {
            const rate = (added / options.statsEvery).toFixed(1);
            const counts = flightPlanCounts();
            log(`received ${stats.total} (+${added}, ${rate}/s), ${formatBytes(stats.bytes)} | flights ${counts.flights}, with route ${counts.withRoute} | ${formatCounts(stats.byMessageType, 3)}`);
            writeFlightPlans();
        }
        writeStatus('running');
    }

    function printSummary(summary) {
        const seconds = summary.seconds;
        const rate = seconds > 0 ? (stats.total / seconds).toFixed(1) : '0';
        console.log('');
        console.log(`Summary (${runName})`);
        console.log(`  connected        ${stats.connectedAt ? 'yes' : 'no'}${stats.boundAt ? ', bound to queue' : ', never bound to queue'}`);
        console.log(`  messages         ${stats.total} in ${seconds} s (${rate}/s), ${formatBytes(stats.bytes)} received`);
        console.log(`  services         ${formatCounts(stats.byService, 8)}`);
        console.log(`  message types    ${formatCounts(stats.byMessageType, 20)}`);
        console.log(`  source facility  ${formatCounts(stats.byFacility, 25)}`);
        console.log(`  flight records   ${stats.flightRecords}; by source ${formatCounts(stats.flightSources, 20)}`);
        const counts = summary.flightPlans;
        console.log(`  flight plans     ${counts.flights} flights: ${counts.withCallsign} with callsign, ${counts.withRoute} with route, ${counts.withAircraftAddress} with ICAO address, ${counts.withPosition} with position`);
        const examples = [...flightPlans.flights.values()].filter(f => f.callsign && f.route).slice(0, 5);
        for (const f of examples) {
            const altitude = f.requestedAltitudeFt || f.assignedAltitudeFt;
            console.log(`                   ${f.callsign} ${f.departure || '?'}-${f.arrival || '?'} ${f.aircraftType || ''}${altitude ? ` ${altitude} ft` : ''} [${f.status || '?'}] ${f.route}`);
        }
        console.log(`  root elements    ${formatCounts(stats.byRoot, 8)}`);
        console.log(`  payload kinds    ${formatCounts(stats.byKind, 6)}`);
        console.log(`  redelivered      ${stats.redelivered}`);
        console.log(`  saved            ${writer.records} records${writer.files.length ? ` in ${writer.files.join(', ')}` : ''}`);
        if (stats.errors.length) {
            console.log(`  errors           ${stats.errors.length}; first: ${stats.errors[0].message}`);
        }
        console.log(`  folder           ${runDir}`);
    }

    async function finish() {
        stats.endedAt = new Date().toISOString();
        await writer.close();
        writeFlightPlans();
        const summary = {
            run: runName,
            ...settings,
            save: options.save,
            seconds: Math.round((Date.parse(stats.endedAt) - startedAt.getTime()) / 1000),
            savedRecords: writer.records,
            files: [...writer.files, 'flightplans.json'],
            flightPlans: flightPlanCounts(),
            stats,
        };
        fs.writeFileSync(path.join(runDir, 'summary.json'), `${JSON.stringify(summary, null, 2)}\n`, 'utf8');
        writeStatus('stopped');
        printSummary(summary);
        try { session.dispose(); } catch (_) { /* already gone */ }
        const code = exitCode === EXIT.OK && stats.total === 0 ? EXIT.NO_MESSAGES : exitCode;
        process.exit(code);
    }

    function stop(code) {
        if (stopping) return;
        stopping = true;
        exitCode = code;
        clearInterval(progressTimer);
        clearTimeout(durationTimer);
        try { if (consumer) consumer.disconnect(); } catch (_) { /* already down */ }
        try { session.disconnect(); } catch (_) { /* already down */ }
        // Give the broker a moment to close the flow, then write the summary.
        setTimeout(() => { finish().catch(error => { console.error(error); process.exit(EXIT.CONNECT); }); }, 750);
    }

    if (options.statsEvery > 0) progressTimer = setInterval(progress, options.statsEvery * 1000);
    if (options.duration > 0) {
        durationTimer = setTimeout(() => {
            log(`${options.duration} s elapsed`);
            stop(EXIT.OK);
        }, options.duration * 1000);
    }
    for (const signal of ['SIGINT', 'SIGTERM', 'SIGBREAK']) {
        process.on(signal, () => {
            log(`${signal} received, stopping`);
            stop(EXIT.OK);
        });
    }

    try {
        session.connect();
    } catch (error) {
        log(`could not start the connection: ${error.message}`);
        addError(error.message);
        stop(EXIT.CONNECT);
    }
}

module.exports = {
    EXIT,
    parseArgs,
    rootElementName,
    classify,
    RecordWriter,
};

if (require.main === module) main();
