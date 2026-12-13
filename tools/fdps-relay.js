#!/usr/bin/env node
/**
 * FAA SWIM FDPS relay for the dashboard.
 *
 * Consumes the FDPS queue named by FDPS_QUEUE and writes, under runtime/:
 *   fdps-flightplans.json   current flight plans merged per GUFI (callsign, airports, route, aircraft,
 *                           altitudes, status, latest position), rewritten every FDPS_SNAPSHOT_SECONDS
 *                           and reloaded on start, because FDPS sends a full plan only when it is
 *                           filed or amended
 *   fdps-tracks.json        recent position reports per flight (one point per FDPS_TRACK_SPACING_SECONDS
 *                           over the last FDPS_TRACK_MINUTES), rewritten every FDPS_TRACK_SNAPSHOT_SECONDS
 *                           and reloaded on start
 *   fdps-messages.ndjson    recent raw messages, rotated to fdps-messages.1.ndjson at FDPS_MESSAGE_LOG_MB
 *   fdps-status.json        connection status and counts
 *
 * server.js starts it when FDPS_ENABLED=true or fdps.enabled is true; npm run fdps:relay runs it directly.
 *
 * Settings, from the environment or .env:
 *   FDPS_USERNAME, FDPS_PASSWORD, FDPS_QUEUE (required)
 *   FDPS_URL (default tcps://ems4.swim.faa.gov:55443), FDPS_VPN (default FDPS),
 *   FDPS_SSL_VALIDATE_CERTIFICATE (default false), FDPS_SNAPSHOT_SECONDS (default 15),
 *   FDPS_MESSAGE_LOG_MB (default 20), FDPS_TRACK_MINUTES (default 60),
 *   FDPS_TRACK_SPACING_SECONDS (default 30), FDPS_TRACK_SNAPSHOT_SECONDS (default 60)
 */

require('dotenv').config({ path: require('path').resolve(__dirname, '..', '.env'), quiet: true });

const fs = require('fs');
const path = require('path');
const solace = require('solclientjs').debug;
const { parseFdpsPayload } = require('../lib/fdps-parser');
const { FlightPlanStore } = require('../lib/fdps-flightplans');
const { TrackStore } = require('../lib/fdps-positions');
const { decodePayload, userProperties, destinationName, messageLabels } = require('../lib/fdps-message');

const url = process.env.FDPS_URL || 'tcps://ems4.swim.faa.gov:55443';
const vpn = process.env.FDPS_VPN || 'FDPS';
const username = process.env.FDPS_USERNAME;
const password = process.env.FDPS_PASSWORD;
const queue = process.env.FDPS_QUEUE;
const sslValidateCertificate =
    String(process.env.FDPS_SSL_VALIDATE_CERTIFICATE || 'false').toLowerCase() === 'true';
const snapshotSeconds = Math.max(Number(process.env.FDPS_SNAPSHOT_SECONDS) || 15, 1);
const messageLogBytes = Math.max(Number(process.env.FDPS_MESSAGE_LOG_MB) || 20, 1) * 1024 * 1024;
const trackMinutes = Math.max(Number(process.env.FDPS_TRACK_MINUTES) || 60, 1);
const trackSpacingSeconds = Math.max(Number(process.env.FDPS_TRACK_SPACING_SECONDS) || 30, 1);
const trackSnapshotSeconds = Math.max(Number(process.env.FDPS_TRACK_SNAPSHOT_SECONDS) || 60, 5);

if (!username || !password || !queue) {
    console.error('Missing FDPS_USERNAME, FDPS_PASSWORD, or FDPS_QUEUE.');
    process.exit(1);
}

const outputDir = path.resolve(__dirname, '..', 'runtime');
const outputFile = path.join(outputDir, 'fdps-messages.ndjson');
const previousOutputFile = path.join(outputDir, 'fdps-messages.1.ndjson');
const statusFile = path.join(outputDir, 'fdps-status.json');
const flightPlanFile = path.join(outputDir, 'fdps-flightplans.json');
const trackFile = path.join(outputDir, 'fdps-tracks.json');
fs.mkdirSync(outputDir, { recursive: true });

const flightPlans = new FlightPlanStore();
const tracks = new TrackStore({ windowMs: trackMinutes * 60 * 1000, spacingMs: trackSpacingSeconds * 1000 });
let flightPlansChanged = false;
let tracksChanged = false;
let snapshotAt = null;
let tracksSnapshotAt = null;

function timestamp() {
    return new Date().toISOString();
}

function loadSnapshot(file, store, label) {
    if (!fs.existsSync(file)) return;
    try {
        const restored = store.load(JSON.parse(fs.readFileSync(file, 'utf8')));
        console.log(`[${timestamp()}] Restored ${restored} ${label} from ${file}`);
    } catch (error) {
        console.warn(`[${timestamp()}] Could not restore ${label}: ${error.message}`);
    }
}

// Writes to a temporary file and renames it, so readers never see a partial file.
function writeSnapshot(file, snapshot, label) {
    const temporary = `${file}.tmp`;
    try {
        fs.writeFileSync(temporary, JSON.stringify(snapshot), 'utf8');
        fs.renameSync(temporary, file);
        return true;
    } catch (error) {
        console.warn(`[${timestamp()}] Could not write ${label}: ${error.message}`);
        return false;
    }
}

function writeFlightPlans() {
    flightPlans.prune();
    if (writeSnapshot(flightPlanFile, flightPlans.snapshot(), 'flight plans')) {
        snapshotAt = timestamp();
        flightPlansChanged = false;
    }
}

function writeTracks() {
    tracks.prune(Date.now(), new Set(flightPlans.flights.keys()));
    if (writeSnapshot(trackFile, tracks.snapshot(), 'tracks')) {
        tracksSnapshotAt = timestamp();
        tracksChanged = false;
    }
}

loadSnapshot(flightPlanFile, flightPlans, 'flight plans');
loadSnapshot(trackFile, tracks, 'tracks');

let messageLogSize = fs.existsSync(outputFile) ? fs.statSync(outputFile).size : 0;

function appendMessage(record) {
    const line = `${JSON.stringify(record)}\n`;
    if (messageLogSize > 0 && messageLogSize + Buffer.byteLength(line) > messageLogBytes) {
        try {
            fs.renameSync(outputFile, previousOutputFile);
            messageLogSize = 0;
        } catch (error) {
            console.warn(`[${timestamp()}] Could not rotate ${outputFile}: ${error.message}`);
        }
    }
    fs.appendFileSync(outputFile, line, 'utf8');
    messageLogSize += Buffer.byteLength(line);
}

const factoryProperties = new solace.SolclientFactoryProperties();
factoryProperties.profile = solace.SolclientFactoryProfiles.version10_5;
solace.SolclientFactory.init(factoryProperties);
solace.SolclientFactory.setLogLevel(solace.LogLevel.WARN);

const sessionProperties = new solace.SessionProperties({
    url,
    vpnName: vpn,
    userName: username,
    password,
    sslValidateCertificate,
});

let session;
let consumer;
let connected = false;
let received = 0;
let lastMessageAt = null;

function writeStatus(overrides = {}) {
    const status = {
        provider: 'faa-fdps',
        status: connected ? 'connected' : 'disconnected',
        connected,
        queue,
        vpn,
        received,
        lastMessageAt,
        flightPlans: flightPlans.size,
        flightPlansSnapshotAt: snapshotAt,
        tracks: tracks.size,
        tracksSnapshotAt,
        updatedAt: timestamp(),
        ...overrides,
    };
    fs.writeFileSync(statusFile, `${JSON.stringify(status, null, 2)}\n`, 'utf8');
}

writeStatus({ status: 'starting' });

const heartbeat = setInterval(() => writeStatus(), 30000);
const snapshotTimer = setInterval(() => {
    if (!flightPlansChanged) return;
    writeFlightPlans();
    writeStatus();
}, snapshotSeconds * 1000);
const trackTimer = setInterval(() => {
    if (tracksChanged) writeTracks();
}, trackSnapshotSeconds * 1000);

function handleMessage(message) {
    received++;
    lastMessageAt = timestamp();
    try {
        const payload = decodePayload(message, solace.MessageType);
        const labels = messageLabels(userProperties(message), destinationName(message));
        const parsed = parseFdpsPayload(payload.text);
        for (const flight of parsed.flights) {
            const record = flightPlans.update(flight, lastMessageAt);
            if (!record) continue;
            flightPlansChanged = true;
            if (flight.position && tracks.add(record.key, flight.position)) tracksChanged = true;
        }
        appendMessage({
            receivedAt: lastMessageAt,
            applicationMessageId: message.getApplicationMessageId?.() || null,
            ...labels,
            format: parsed.format,
            rootName: parsed.rootName,
            flightCount: parsed.flights.length,
            identifiers: parsed.identifiers,
            parseError: parsed.parseError || payload.error || null,
            payload: payload.text,
        });
    } catch (error) {
        console.error(`[${timestamp()}] FDPS message ${received} failed: ${error.message}`);
    } finally {
        message.acknowledge();
    }
}

function connectConsumer() {
    consumer = session.createMessageConsumer({
        queueDescriptor: { name: queue, type: solace.QueueType.QUEUE },
        acknowledgeMode: solace.MessageConsumerAcknowledgeMode.CLIENT,
        createIfMissing: false,
    });

    consumer.on(solace.MessageConsumerEventName.UP, () => {
        console.log(`[${timestamp()}] FDPS queue consumer ready: ${queue}`);
        writeStatus();
    });

    consumer.on(solace.MessageConsumerEventName.CONNECT_FAILED_ERROR, (event) => {
        console.error(`[${timestamp()}] FDPS queue bind failed: ${event?.infoStr || 'unknown error'}`);
        writeStatus({ status: 'bind_failed', error: event?.infoStr || 'unknown error' });
    });

    consumer.on(solace.MessageConsumerEventName.DOWN, () => {
        console.warn(`[${timestamp()}] FDPS queue consumer disconnected`);
        writeStatus({ status: 'consumer_down' });
    });

    consumer.on(solace.MessageConsumerEventName.MESSAGE, handleMessage);
    consumer.connect();
}

session = solace.SolclientFactory.createSession(sessionProperties);

session.on(solace.SessionEventCode.UP_NOTICE, () => {
    connected = true;
    console.log(`[${timestamp()}] FDPS broker connected: ${url}`);
    writeStatus();
    connectConsumer();
});

session.on(solace.SessionEventCode.CONNECT_FAILED_ERROR, (event) => {
    connected = false;
    console.error(`[${timestamp()}] FDPS broker connection failed: ${event?.infoStr || 'unknown error'}`);
    writeStatus({ status: 'connection_failed', error: event?.infoStr || 'unknown error' });
});

session.on(solace.SessionEventCode.DISCONNECTED, () => {
    connected = false;
    console.warn(`[${timestamp()}] FDPS broker disconnected`);
    writeStatus();
});

function stop() {
    clearInterval(heartbeat);
    clearInterval(snapshotTimer);
    clearInterval(trackTimer);
    writeFlightPlans();
    writeTracks();
    try {
        if (consumer) {
            consumer.disconnect();
            consumer.dispose();
        }
        if (session) session.disconnect();
    } finally {
        setTimeout(() => process.exit(0), 250);
    }
}

process.on('SIGINT', stop);
process.on('SIGTERM', stop);

session.connect();
