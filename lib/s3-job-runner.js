// Main-thread side of the S3 job worker (lib/s3-worker.js).
// run(job, args) posts a job to the worker and resolves with its result.
// A job that is still running is not queued again (returns null), which also
// keeps slow jobs from piling up on their setInterval schedules.
// If the worker dies, pending jobs reject and a new worker starts on the next run().
const path = require('path');
const { Worker } = require('worker_threads');
const logger = require('./logger');

class S3JobRunner {
    constructor({ onCounters } = {}) {
        this.onCounters = onCounters || (() => {});
        this.worker = null;
        this.nextId = 1;
        this.pending = new Map();   // id -> { resolve, reject, job }
        this.running = new Set();   // job names currently in the worker
    }

    _ensureWorker() {
        if (this.worker) return this.worker;
        const worker = new Worker(path.join(__dirname, 's3-worker.js'));
        worker.unref(); // never keep the process alive on its own
        worker.on('message', (msg) => {
            const p = this.pending.get(msg.id);
            if (!p) return;
            this.pending.delete(msg.id);
            this.running.delete(p.job);
            if (msg.counters) {
                try { this.onCounters(msg.counters); } catch (e) { /* ignore */ }
            }
            if (msg.ok) p.resolve(msg.result);
            else p.reject(new Error(`S3 job ${p.job} failed in worker: ${msg.error}`));
        });
        worker.on('error', (err) => {
            logger.error('[s3-worker] crashed:', err);
        });
        worker.on('exit', (code) => {
            if (this.worker === worker) this.worker = null;
            for (const [id, p] of this.pending) {
                p.reject(new Error(`S3 worker exited (code ${code}) while running ${p.job}`));
                this.pending.delete(id);
            }
            this.running.clear();
            if (code !== 0 && !this._stopping) logger.warn(`[s3-worker] exited with code ${code}; it will restart on the next job`);
        });
        this.worker = worker;
        logger.info('[s3-worker] started');
        return worker;
    }

    run(job, args = {}) {
        if (this.running.has(job)) {
            logger.info(`[s3-worker] ${job} still running from last interval, skipping`);
            return Promise.resolve(null);
        }
        const worker = this._ensureWorker();
        const id = this.nextId++;
        this.running.add(job);
        return new Promise((resolve, reject) => {
            this.pending.set(id, { resolve, reject, job });
            worker.postMessage({ id, job, args });
        });
    }

    async stop() {
        this._stopping = true;
        if (this.worker) await this.worker.terminate();
    }
}

module.exports = S3JobRunner;
