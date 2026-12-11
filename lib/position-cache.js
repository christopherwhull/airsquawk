const { listS3Files, downloadAndParseS3File } = require('./s3-helpers');
const logger = require('./logger');

/**
 * Position Cache Manager
 * Maintains an in-memory cache of all position data for the last 7 days
 * Refreshes periodically in the background
 */
class PositionCache {
    constructor(s3, buckets = {}, options = {}) {
        this.s3 = s3;
        this.readBucket = buckets.read || 'aircraft-data';
        this.writeBucket = buckets.write || 'aircraft-data-new';
        
        // Cache storage: array of position records
        this.positions = [];
        this.positionsByHex = {}; // Index by ICAO hex for fast lookup
        
        // Cache metadata
        this.lastRefresh = 0;
        this.refreshInterval = 5 * 60 * 1000; // 5 minutes
        this.isRefreshing = false;
        this.isInitialLoad = true;
        
        // Retention
        this.retentionMs = 7 * 24 * 60 * 60 * 1000; // 7 days
        // Hard cap on cached positions (oldest dropped first). At simulator scale
        // (thousands of aircraft) 7 days would be hundreds of millions of records.
        this.maxPositions = options.maxPositions || 2000000;

        // Invariant: this.positions and every positionsByHex[hex] list are sorted
        // oldest-first, so expiry/overflow trimming only ever removes a prefix.

        // Incremental S3 refresh: `${bucket}/${key}` -> LastModified (ms) of files already ingested
        this.processedFiles = new Map();
        // Timestamp of the first live addPosition(); S3 records at/after this are
        // already in the cache via the live feed and are skipped on refresh.
        this.liveSince = null;
        this._lastTrim = 0;

        // Callback when cache is fully loaded
        this.onLoadComplete = options.onLoadComplete || null;
        
        // Start background refresh
        this._startBackgroundRefresh();
    }
    
    /**
     * Load all position data from S3 for the last 7 days
     */
    async loadAllPositions() {
        if (this.isRefreshing) {
            logger.info('[PositionCache] Already refreshing, skipping...');
            return this.positions;
        }
        
        this.isRefreshing = true;
        const startTime = Date.now();
        
        try {
            const now = Date.now();
            const cutoff = now - this.retentionMs;
            
            logger.info(`[PositionCache] ${this.isInitialLoad ? 'Loading' : 'Refreshing'} positions from last 7 days (cutoff: ${new Date(cutoff).toISOString()})`);

            const allPositions = [];
            const listedFiles = new Set();

            // Load from both buckets (only files not already ingested)
            for (const bucket of [this.readBucket, this.writeBucket]) {
                try {
                    // Load minute files first page (most recent files)
                    const s3Files = await listS3Files(this.s3, bucket, 'data/piaware_aircraft_log', 1000, 10);

                    const minuteFiles = (s3Files || [])
                        .filter(f => f.Key && f.Key.includes('piaware_aircraft_log'))
                        .sort((a, b) => new Date(b.LastModified) - new Date(a.LastModified));

                    let newFiles = 0;
                    for (const file of minuteFiles) {
                        const fileId = `${bucket}/${file.Key}`;
                        const lastMod = new Date(file.LastModified).getTime();
                        listedFiles.add(fileId);
                        if (this.processedFiles.get(fileId) === lastMod) continue;
                        newFiles++;
                        try {
                            const data = await downloadAndParseS3File(this.s3, bucket, file.Key);
                            this.processedFiles.set(fileId, lastMod);
                            // Extract aircraft array from {aircraft: [...]} structure
                            const records = data?.aircraft || (Array.isArray(data) ? data : []);
                            if (!Array.isArray(records) || records.length === 0) continue;
                            
                            for (const rec of records) {
                                if (!rec.lat || !rec.lon || typeof rec.lat !== 'number' || typeof rec.lon !== 'number') continue;
                                
                                // Use timestamp from record or file modification time
                                let timestamp = rec.timestamp;
                                if (typeof timestamp === 'string') {
                                    timestamp = new Date(timestamp).getTime();
                                } else if (typeof timestamp !== 'number') {
                                    timestamp = new Date(file.LastModified).getTime();
                                }
                                
                                // Filter by age; skip what the live feed already holds
                                if (timestamp < cutoff) continue;
                                if (this.liveSince !== null && timestamp >= this.liveSince) continue;

                                allPositions.push({
                                    hex: rec.hex || rec.ICAO,
                                    callsign: rec.callsign || rec.flight || '',
                                    lat: rec.lat,
                                    lon: rec.lon,
                                    alt: rec.alt || rec.altitude || 0,
                                    gs: rec.gs || rec.ground_speed || 0,
                                    timestamp: timestamp,
                                    rssi: rec.rssi || null,
                                    squawk: rec.squawk || null
                                });
                            }
                        } catch (err) {
                            logger.error(`[PositionCache] Error processing ${file.Key}: ${err.message}`);
                        }
                    }
                    if (newFiles > 0) logger.info(`[PositionCache] Ingested ${newFiles} new minute files from ${bucket}`);
                } catch (err) {
                    logger.error(`[PositionCache] Error loading from bucket ${bucket}: ${err.message}`);
                }
            }
            // Forget files that have aged out of the listing so the map doesn't grow forever
            for (const fileId of this.processedFiles.keys()) {
                if (!listedFiles.has(fileId)) this.processedFiles.delete(fileId);
            }

            let added = 0;
            if (allPositions.length > 0) {
                // Oldest first; dedupe hex+timestamp within the new batch
                allPositions.sort((a, b) => a.timestamp - b.timestamp);
                const seen = new Set();
                const fresh = [];
                for (const pos of allPositions) {
                    const key = `${pos.hex}:${pos.timestamp}`;
                    if (!seen.has(key)) {
                        seen.add(key);
                        fresh.push(pos);
                    }
                }
                added = fresh.length;
                // Merge into the live array as it is *now* (addPosition may have run
                // during the awaits above), then rebuild the per-hex index.
                this.positions = PositionCache._mergeSorted(this.positions, fresh);
                this._rebuildIndex();
            }
            this._trim();
            this.lastRefresh = now;

            const duration = Date.now() - startTime;
            logger.info(`[PositionCache] +${added} positions from S3; cache holds ${this.positions.length} (${duration}ms)`);
            
            // Trigger callback if this is initial load and callback exists
            if (this.isInitialLoad && this.onLoadComplete) {
                this.isInitialLoad = false;
                logger.info('[PositionCache] Triggering onLoadComplete callback...');
                try {
                    this.onLoadComplete(this.positions);
                } catch (err) {
                    logger.error('[PositionCache] Error in onLoadComplete callback:', err);
                }
            }
            
            return this.positions;
        } catch (err) {
            logger.error(`[PositionCache] Error loading positions: ${err.message}`, err);
            return this.positions; // Return existing cache on error
        } finally {
            this.isRefreshing = false;
        }
    }
    
    /**
     * Get all positions (from cache)
     */
    getPositions(filterFn = null) {
        if (filterFn) {
            return this.positions.filter(filterFn);
        }
        return this.positions;
    }
    
    /**
     * Get positions for a specific aircraft
     */
    getAircraftPositions(hex) {
        return this.positionsByHex[hex] || [];
    }
    
    /**
     * Get positions within a time window
     */
    getPositionsByTimeWindow(hours) {
        const cutoff = Date.now() - (hours * 60 * 60 * 1000);
        // positions is oldest-first: binary-search the first index >= cutoff
        const arr = this.positions;
        let lo = 0, hi = arr.length;
        while (lo < hi) {
            const mid = (lo + hi) >>> 1;
            if (arr[mid].timestamp < cutoff) lo = mid + 1; else hi = mid;
        }
        return arr.slice(lo);
    }
    
    /**
     * For each aircraft whose newest position is within `recentMs`, return its
     * newest `perHex` positions (oldest-first). Used by live-marker polling so it
     * doesn't have to download a whole time window to find the current aircraft.
     */
    getRecentTrails(recentMs, perHex) {
        const cutoff = Date.now() - recentMs;
        const out = [];
        for (const hex in this.positionsByHex) {
            const list = this.positionsByHex[hex];
            if (!list.length || list[list.length - 1].timestamp < cutoff) continue;
            for (let i = Math.max(0, list.length - perHex); i < list.length; i++) out.push(list[i]);
        }
        return out;
    }

    /**
     * Get positions within a geographic bounding box
     */
    getPositionsByBounds(minLat, maxLat, minLon, maxLon) {
        return this.positions.filter(p => 
            p.lat >= minLat && p.lat <= maxLat && 
            p.lon >= minLon && p.lon <= maxLon
        );
    }
    
    /**
     * Add a new position to the cache
     */
    addPosition(position) {
        // Validate position data
        if (!position || !position.hex || !position.lat || !position.lon) {
            return false;
        }
        
        // Ensure timestamp is a number
        let timestamp = position.timestamp;
        if (typeof timestamp === 'string') {
            timestamp = new Date(timestamp).getTime();
        }
        if (!timestamp || isNaN(timestamp)) {
            timestamp = Date.now();
        }
        
        // Check if position is within retention window
        const cutoff = Date.now() - this.retentionMs;
        if (timestamp < cutoff) {
            return false; // Too old, don't add
        }
        
        // Create standardized position record
        const pos = {
            hex: position.hex,
            callsign: position.flight || position.callsign || '',
            lat: position.lat,
            lon: position.lon,
            alt: position.alt || position.alt_baro || 0,
            gs: position.gs || 0,
            track: position.track || 0,
            timestamp: timestamp,
            registration: position.registration || '',
            aircraft_type: position.aircraft_type || '',
            airline: position.airline || '',
            squawk: position.squawk || null,
            category: position.category || null
        };
        
        if (this.liveSince === null) this.liveSince = timestamp;

        // Append, keeping oldest-first order (live positions normally arrive in time order)
        const last = this.positions[this.positions.length - 1];
        if (last && timestamp < last.timestamp) {
            // Rare out-of-order arrival: insert in place
            const arr = this.positions;
            let lo = 0, hi = arr.length;
            while (lo < hi) {
                const mid = (lo + hi) >>> 1;
                if (arr[mid].timestamp <= timestamp) lo = mid + 1; else hi = mid;
            }
            arr.splice(lo, 0, pos);
            const list = this.positionsByHex[pos.hex] || (this.positionsByHex[pos.hex] = []);
            let i = list.length;
            while (i > 0 && list[i - 1].timestamp > timestamp) i--;
            list.splice(i, 0, pos);
        } else {
            this.positions.push(pos);
            (this.positionsByHex[pos.hex] || (this.positionsByHex[pos.hex] = [])).push(pos);
        }

        // Drop expired / over-cap positions at most once a minute
        const nowMs = Date.now();
        if (nowMs - this._lastTrim >= 60000) this._trim();

        return true;
    }

    /**
     * Drop the oldest positions: anything past retention, plus any overflow beyond
     * maxPositions. Both are a prefix of the oldest-first array, so this is one
     * splice plus per-hex prefix splices (O(removed)) instead of a full rescan.
     */
    _trim() {
        this._lastTrim = Date.now();
        const cutoff = this._lastTrim - this.retentionMs;
        const arr = this.positions;
        let drop = Math.max(0, arr.length - this.maxPositions);
        while (drop < arr.length && arr[drop].timestamp < cutoff) drop++;
        if (drop === 0) return;
        const removed = arr.splice(0, drop);
        const perHex = new Map();
        for (const p of removed) perHex.set(p.hex, (perHex.get(p.hex) || 0) + 1);
        for (const [hex, n] of perHex) {
            const list = this.positionsByHex[hex];
            if (!list) continue;
            if (n >= list.length) delete this.positionsByHex[hex];
            else list.splice(0, n);
        }
    }

    _rebuildIndex() {
        const idx = {};
        for (const pos of this.positions) {
            (idx[pos.hex] || (idx[pos.hex] = [])).push(pos);
        }
        this.positionsByHex = idx;
    }

    /** Merge two oldest-first arrays into a new oldest-first array. */
    static _mergeSorted(a, b) {
        if (a.length === 0) return b;
        if (b.length === 0) return a;
        if (a[a.length - 1].timestamp <= b[0].timestamp) return a.concat(b);
        if (b[b.length - 1].timestamp <= a[0].timestamp) return b.concat(a);
        const out = new Array(a.length + b.length);
        let i = 0, j = 0, k = 0;
        while (i < a.length && j < b.length) {
            out[k++] = (a[i].timestamp <= b[j].timestamp) ? a[i++] : b[j++];
        }
        while (i < a.length) out[k++] = a[i++];
        while (j < b.length) out[k++] = b[j++];
        return out;
    }

    /**
     * Get cache statistics
     */
    getStats() {
        const now = Date.now();
        // Oldest-first, so the oldest position is simply the first one
        const oldestAge = this.positions.length > 0 ? now - this.positions[0].timestamp : 0;

        // Count unique flights (callsigns) and airlines (first 3 letters of callsign)
        const uniqueFlights = new Set();
        const uniqueAirlines = new Set();
        for (const pos of this.positions) {
            if (pos.callsign && pos.callsign.trim()) {
                const callsign = pos.callsign.trim();
                uniqueFlights.add(callsign);
                // Extract airline code (first 3 letters) - skip tail numbers starting with N
                if (callsign.length >= 3 && !callsign.startsWith('N')) {
                    const airlineCode = callsign.substring(0, 3).toUpperCase();
                    uniqueAirlines.add(airlineCode);
                }
            }
        }
        
        return {
            totalPositions: this.positions.length,
            uniqueAircraft: Object.keys(this.positionsByHex).length,
            uniqueFlights: uniqueFlights.size,
            uniqueAirlines: uniqueAirlines.size,
            oldestPositionAge: oldestAge,
            oldestPositionDate: new Date(now - oldestAge).toISOString(),
            lastRefresh: new Date(this.lastRefresh).toISOString(),
            // Estimate (~250 bytes/record); serializing millions of records to measure was too costly
            cacheMemoryMb: (this.positions.length * 250 / 1024 / 1024).toFixed(2)
        };
    }
    
    /**
     * Start background refresh
     */
    _startBackgroundRefresh() {
        setInterval(async () => {
            try {
                logger.debug('[PositionCache] Background refresh starting...');
                await this.loadAllPositions();
                logger.debug('[PositionCache] Background refresh completed');
            } catch (err) {
                logger.error('[PositionCache] Background refresh error:', err.message);
            }
        }, this.refreshInterval);
        
        // Initial load
        this.loadAllPositions().catch(err => logger.error('[PositionCache] Initial load error:', err.message));
    }
    
    /**
     * Force immediate refresh
     */
    async refresh() {
        return this.loadAllPositions();
    }
    
    /**
     * Clear cache
     */
    clear() {
        this.positions = [];
        this.positionsByHex = {};
        this.processedFiles.clear(); // next refresh re-ingests everything
        this.liveSince = null;
        logger.info('[PositionCache] Cache cleared');
    }
}

module.exports = PositionCache;
