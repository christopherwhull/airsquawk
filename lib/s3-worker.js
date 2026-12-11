// Worker thread that runs the heavy S3 background jobs (downloading/parsing minute
// files, building hourly/flight files, airline/squawk aggregates) off the main
// event loop, so the live feed, socket.io and the API stay responsive.
//
// Protocol: main posts { id, job, args }; the worker replies
// { id, ok, result | error, counters } where counters are the S3 read/write
// tallies accumulated during the job (merged into the main globalCache).
const { parentPort } = require('worker_threads');
const { S3Client } = require('@aws-sdk/client-s3');
const config = require('../config-loader');
const jobs = require('./s3-jobs');
const { computeAirlineStatsData, computeSquawkTransitionsData, remakeHourlyRollup } = require('./aggregators');

const READ_BUCKET = config.buckets.readBucket;
const WRITE_BUCKET = config.buckets.writeBucket;

const s3 = new S3Client({
    endpoint: config.s3.endpoint,
    region: config.s3.region,
    credentials: config.s3.credentials,
    forcePathStyle: config.s3.forcePathStyle,
});
jobs.init({ s3, readBucket: READ_BUCKET, writeBucket: WRITE_BUCKET });

const handlers = {
    async buildHourlyPositions() {
        await jobs.buildHourlyPositionsFromS3();
        return null;
    },
    async buildFlights({ receiverLat, receiverLon } = {}) {
        jobs.setReceiver(receiverLat, receiverLon);
        await jobs.buildFlightsFromS3();
        return null;
    },
    async airlineStats({ windows = ['1h', '6h', '24h'] } = {}) {
        const out = {};
        for (const k of windows) out[k] = await computeAirlineStatsData(s3, READ_BUCKET, WRITE_BUCKET, k);
        return out;
    },
    async squawkTransitions({ hours = [1, 6, 24] } = {}) {
        const out = {};
        for (const h of hours) out[`h${h}`] = await computeSquawkTransitionsData(s3, READ_BUCKET, h, 'read');
        return out;
    },
    async remakeHourlyRollup() {
        const cache = {};
        await remakeHourlyRollup(s3, READ_BUCKET, WRITE_BUCKET, cache);
        return { lastHourlyRollup: cache.lastHourlyRollup || null };
    },
};

parentPort.on('message', async ({ id, job, args }) => {
    try {
        const handler = handlers[job];
        if (!handler) throw new Error(`Unknown S3 job: ${job}`);
        const result = await handler(args);
        parentPort.postMessage({ id, ok: true, result, counters: jobs.takeCounters() });
    } catch (err) {
        parentPort.postMessage({ id, ok: false, error: (err && err.stack) || String(err), counters: jobs.takeCounters() });
    }
});
