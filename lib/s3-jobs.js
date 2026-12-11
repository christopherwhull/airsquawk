// S3 build jobs (hourly position files, flight building), moved out of server.js so they
// can run in a worker thread (lib/s3-worker.js) instead of on the main event loop.
// The job bodies are unchanged; this module supplies the same names they used in
// server.js (s3, bucket names, globalCache counters, receiver position, helpers).
const fs = require('fs');
const path = require('path');
const { PutObjectCommand, HeadObjectCommand } = require('@aws-sdk/client-s3');
const { getAirlineDatabase } = require('./databases');
const { registration_from_hexid } = require('./registration');
const { listS3Files, downloadAndParseS3File } = require('./s3-helpers');
const logger = require('./logger');
const aircraftDB = require('./aircraft-database');
const aircraftTypesDB = require('./aircraft-types-db');

const ROOT_DIR = path.join(__dirname, '..');

let s3 = null;
let BUCKET_NAME = null;
let WRITE_BUCKET_NAME = null;
let receiver_lat = 0.0, receiver_lon = 0.0;
// S3 activity counters; the worker reports and resets them after each job
// and the main thread adds them into its globalCache.
const globalCache = { s3Reads: 0, s3Writes: 0, s3Errors: 0, lastRead: null, lastWrite: null };

function init(opts) {
    s3 = opts.s3;
    BUCKET_NAME = opts.readBucket;
    WRITE_BUCKET_NAME = opts.writeBucket;
}

function setReceiver(lat, lon) {
    receiver_lat = lat || 0.0;
    receiver_lon = lon || 0.0;
}

function takeCounters() {
    const out = { ...globalCache };
    globalCache.s3Reads = 0; globalCache.s3Writes = 0; globalCache.s3Errors = 0;
    globalCache.lastRead = null; globalCache.lastWrite = null;
    return out;
}

function calculate_distance(lat1, lon1, lat2, lon2) {
    const R = 3440.065; // Radius of Earth in nautical miles
    const toRad = (deg) => deg * Math.PI / 180;
    const lat1_rad = toRad(lat1);
    const lat2_rad = toRad(lat2);
    const delta_lat = toRad(lat2 - lat1);
    const delta_lon = toRad(lon2 - lon1);
    const a = Math.sin(delta_lat / 2) ** 2 + Math.cos(lat1_rad) * Math.cos(lat2_rad) * Math.sin(delta_lon / 2) ** 2;
    const c = 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
    return R * c;
}

function calculate_slant_distance(horizontal_dist, altitude_ft) {
    const alt_nm = altitude_ft / 6076.12; // feet to nautical miles
    return Math.sqrt(horizontal_dist ** 2 + alt_nm ** 2);
}

// Hourly files known to exist for closed hours; they are never rebuilt, so later
// runs skip them without touching S3.
const builtHourlyKeys = new Set();
let buildHourlyInFlight = false;
// Only the current and previous hour can still gain minute files (a minute file
// lands just after its minute ends), so only those are rebuilt on every run.
const HOURLY_REBUILD_HOURS = 2;

async function buildHourlyPositionsFromS3() {
    if (buildHourlyInFlight) {
        logger.info('Hourly position build still running from last interval, skipping');
        return;
    }
    buildHourlyInFlight = true;
    try {
        logger.info('Building hourly position aggregations from S3 minute files...');

        const now = Date.now();

        // List minute files once per run (lazily, only if some hour needs building)
        let allS3Files = null;
        const getMinuteFiles = async () => {
            if (allS3Files) return allS3Files;
            const writeFiles = (await listS3Files(s3, WRITE_BUCKET_NAME, 'data/piaware_aircraft_log') || []).map(f => ({ ...f, bucket: WRITE_BUCKET_NAME }));
            const readFiles = (await listS3Files(s3, BUCKET_NAME, 'data/piaware_aircraft_log') || []).map(f => ({ ...f, bucket: BUCKET_NAME }));
            allS3Files = [...writeFiles, ...readFiles].filter(f => f.Key && f.Key.includes('piaware_aircraft_log'));
            return allS3Files;
        };

        // Build missing hours for the past 7 days once; rebuild only the open hours every run
        for (let hoursBack = 167; hoursBack >= 0; hoursBack--) {
            const targetTime = now - (hoursBack * 60 * 60 * 1000);
            const targetDate = new Date(targetTime);
            const year = targetDate.getUTCFullYear();
            const month = (targetDate.getUTCMonth() + 1).toString().padStart(2, '0');
            const day = targetDate.getUTCDate().toString().padStart(2, '0');
            const hour = targetDate.getUTCHours().toString().padStart(2, '0');
            
            const hourStart = new Date(Date.UTC(year, targetDate.getUTCMonth(), targetDate.getUTCDate(), targetDate.getUTCHours())).getTime();
            const hourEnd = hourStart + (60 * 60 * 1000);
            
            const hourlyKey = `data/hourly/positions_${year}${month}${day}_${hour}00.json`;
            const isOpenHour = hoursBack < HOURLY_REBUILD_HOURS;

            if (!isOpenHour) {
                // Closed hour: build only if its file doesn't exist yet. Files are only
                // written with total_positions > 0, so existence means it's complete.
                if (builtHourlyKeys.has(hourlyKey)) continue;
                try {
                    await s3.send(new HeadObjectCommand({ Bucket: WRITE_BUCKET_NAME, Key: hourlyKey }));
                    builtHourlyKeys.add(hourlyKey);
                    continue;
                } catch (err) {
                    // Not found: build it below
                }
            }

            // Minute files for this hour from both buckets
            const hourMinuteFiles = (await getMinuteFiles())
                .filter(f => {
                    const fileTime = new Date(f.LastModified).getTime();
                    return fileTime >= hourStart && fileTime < hourEnd;
                })
                .sort((a, b) => new Date(a.LastModified) - new Date(b.LastModified)); // Sort by time
            
            if (hourMinuteFiles.length === 0) {
                logger.debug(`No minute files found for hour ${year}${month}${day}_${hour}00 to aggregate`);
                if (!isOpenHour) builtHourlyKeys.add(hourlyKey); // closed and empty: nothing will ever arrive
                continue;
            }
            
            // Aggregate positions from all minute files in this hour
            const hourlyAggregation = {
                hour_start: new Date(hourStart).toISOString(),
                hour_end: new Date(hourEnd).toISOString(),
                total_positions: 0,
                unique_aircraft: new Set(),
                unique_callsigns: new Set(),
                airlines: {},
                positions: []
            };
            
            // Use a Map to deduplicate positions by hex + timestamp
            const positionMap = new Map();
            
            for (const file of hourMinuteFiles) {
                try {
                    const recs = await downloadAndParseS3File(s3, file.bucket, file.Key);
                    for (const r of recs || []) {
                        const hex = (r.hex || r.ICAO || r.icao || '').toString().toLowerCase();
                        const lat = r.lat || r.Latitude || r.latitude;
                        const lon = r.lon || r.Longitude || r.longitude;
                        
                        if (!hex || lat == null || lon == null) continue;
                        
                        const timestamp = r.Last_Seen || r.LastSeen || r.last_seen || new Date(file.LastModified).getTime();
                        const key = `${hex}_${timestamp}`;
                        
                        if (!positionMap.has(key)) {
                            positionMap.set(key, {
                                hex,
                                callsign: (r.flight || r.Ident || r.ident || '').toString().trim(),
                                lat: parseFloat(lat),
                                lon: parseFloat(lon),
                                alt: r.alt_baro || r.Altitude_ft || r.altitude || null,
                                gs: r.gs || r.Speed_kt || null,
                                timestamp
                            });
                        }
                    }
                } catch (err) {
                    logger.warn(`Failed to process ${file.Key} for hourly aggregation:`, err.message);
                }
            }
            
            // Now populate the aggregation from the deduplicated positions
            for (const pos of positionMap.values()) {
                hourlyAggregation.total_positions++;
                hourlyAggregation.unique_aircraft.add(pos.hex);
                
                if (pos.callsign) {
                    hourlyAggregation.unique_callsigns.add(pos.callsign);
                    const airlineCode = pos.callsign.startsWith('N') ? null : pos.callsign.substring(0, 3).toUpperCase();
                    if (!hourlyAggregation.airlines[airlineCode]) {
                        hourlyAggregation.airlines[airlineCode] = 0;
                    }
                    hourlyAggregation.airlines[airlineCode]++;
                }
                
                // Store position data
                hourlyAggregation.positions.push(pos);
            }
            
            // Convert sets to counts
            const summary = {
                hour_start: hourlyAggregation.hour_start,
                hour_end: hourlyAggregation.hour_end,
                total_positions: hourlyAggregation.total_positions,
                unique_aircraft: hourlyAggregation.unique_aircraft.size,
                unique_callsigns: hourlyAggregation.unique_callsigns.size,
                airlines: hourlyAggregation.airlines,
                positions: hourlyAggregation.positions
            };
            
            // Save to S3
            if (summary.total_positions > 0) {
                try {
                    const command = new PutObjectCommand({
                        Bucket: WRITE_BUCKET_NAME,
                        Key: hourlyKey,
                        Body: JSON.stringify(summary),
                        ContentType: 'application/json'
                    });
                    await s3.send(command);
                    globalCache.s3Writes = (globalCache.s3Writes || 0) + 1;
                    globalCache.lastWrite = Date.now();
                    if (!isOpenHour) builtHourlyKeys.add(hourlyKey);
                    logger.info(`Saved hourly position file: ${hourlyKey} (${summary.total_positions} positions, ${summary.unique_aircraft} aircraft)`);
                } catch (err) {
                    logger.error(`Failed to save hourly position file ${hourlyKey}:`, err);
                }
            }
        }

    } catch (error) {
        logger.error('Error building hourly positions from S3:', error);
    } finally {
        buildHourlyInFlight = false;
    }
}

async function buildFlightsFromS3() {
    try {
        logger.info('Building flights from S3 minute files...');
        
        const now = Date.now();
        const twentyFourHoursAgo = now - (24 * 60 * 60 * 1000);
        
        // List ALL minute files and filter by record timestamps (not file modification time)
        // This is critical - files may have old modification times but contain recent data
        const s3Files = await listS3Files(s3, WRITE_BUCKET_NAME, 'data/piaware_aircraft_log'); // Use prefix, but fetch ALL pages
        globalCache.s3Reads = (globalCache.s3Reads || 0) + 1;
        globalCache.lastRead = Date.now();
        logger.info(`[buildFlights] Listed ${(s3Files || []).length} total files in ${WRITE_BUCKET_NAME}`);
        
        const allMinuteFiles = (s3Files || [])
            .filter(f => f.Key && f.Key.includes('piaware_aircraft_log'))
            .sort((a, b) => new Date(a.LastModified) - new Date(b.LastModified));
        
        logger.info(`[buildFlights] Found ${allMinuteFiles.length} minute files matching pattern 'piaware_aircraft_log'`);
        
        if (allMinuteFiles.length === 0) {
            logger.info('No minute files found for flight building');
            // Log first few file names to debug
            const sampleFiles = (s3Files || []).slice(0, 5).map(f => f.Key);
            logger.info(`[buildFlights] Sample files in bucket: ${sampleFiles.join(', ')}`);
            return;
        }
        
        logger.info(`Found ${allMinuteFiles.length} minute files total, loading all to process`);
        
        // Load records from all files
        const allRecords = [];
        for (const file of allMinuteFiles) {
            try {
                const recs = await downloadAndParseS3File(s3, WRITE_BUCKET_NAME, file.Key);
                globalCache.s3Reads = (globalCache.s3Reads || 0) + 1;
                globalCache.lastRead = Date.now();
                for (const r of recs || []) {
                    const hex = (r.hex || r.ICAO || r.icao || '').toString().toLowerCase();
                    const lat = r.lat || r.Latitude || r.latitude;
                    const lon = r.lon || r.Longitude || r.longitude;
                    
                    if (!hex || lat == null || lon == null) continue;
                    
                    // Parse timestamp from record
                    const tsCandidate = r.Last_Seen || r.LastSeen || r.last_seen || r.seen || r.seen_time;
                    let ts = new Date(file.LastModified).getTime();
                    if (typeof tsCandidate === 'number') {
                        ts = tsCandidate > 9999999999 ? tsCandidate : tsCandidate * 1000;
                    } else if (typeof tsCandidate === 'string') {
                        const parsed = new Date(tsCandidate).getTime();
                        if (!isNaN(parsed)) ts = parsed;
                    }
                    
                    // Only include records from last 24 hours
                    if (ts < twentyFourHoursAgo) continue;
                    
                    allRecords.push({
                        hex,
                        ident: (r.flight || r.Ident || r.ident || '').toString().trim(),
                        registration: (r.Registration || r.r || r.registration || r.Reg || '').toString().trim(),
                        airline: (r.Airline || '').toString().trim(),
                        type: (r.aircraft_type || r.t || r.type || r.Type || '').toString().trim(),
                        ts,
                        lat: parseFloat(lat),
                        lon: parseFloat(lon),
                        alt: r.alt_baro || r.Altitude_ft || r.altitude || null,
                        spd: r.gs || r.Speed_kt || null
                    });
                }
            } catch (err) {
                logger.warn(`Failed to process ${file.Key} for flight building:`, err.message);
            }
        }
        
        logger.info(`Loaded ${allRecords.length} position records from ${allMinuteFiles.length} S3 files`);
        
        if (allRecords.length === 0) return;
        
        // Group by ICAO and build flights
        const byIcao = {};
        for (const r of allRecords) {
            if (!byIcao[r.hex]) byIcao[r.hex] = [];
            byIcao[r.hex].push(r);
        }
        
        const GAP_MS = 5 * 60 * 1000; // 5 minutes
        const MIN_DURATION_MS = 0.5 * 60 * 1000; // 0.5 minutes
        const flights = [];
        const activeFlights = [];
        
        for (const hex in byIcao) {
            const recs = byIcao[hex].sort((a, b) => a.ts - b.ts);
            let currentFlight = [];
            
            for (const r of recs) {
                if (currentFlight.length === 0) {
                    currentFlight.push(r);
                    continue;
                }
                
                const prev = currentFlight[currentFlight.length - 1];
                const delta = r.ts - prev.ts;
                
                if (delta > GAP_MS) {
                    // Finalize previous flight
                    const flight = summarizeFlightData(currentFlight);
                    if (flight && (flight.end_ts - flight.start_ts) >= MIN_DURATION_MS) {
                        if (now - flight.end_ts <= GAP_MS) {
                            activeFlights.push(flight);
                        } else {
                            flights.push(flight);
                        }
                    }
                    currentFlight = [r];
                } else {
                    currentFlight.push(r);
                }
            }
            
            // Finalize last flight
            if (currentFlight.length > 0) {
                const flight = summarizeFlightData(currentFlight);
                if (flight && (flight.end_ts - flight.start_ts) >= MIN_DURATION_MS) {
                    if (now - flight.end_ts <= GAP_MS) {
                        activeFlights.push(flight);
                    } else {
                        flights.push(flight);
                    }
                }
            }
        }
        
        // Enrich with airline data
        const airlineDb = await getAirlineDatabase(s3, BUCKET_NAME);
        for (const fl of [...flights, ...activeFlights]) {
            const airlineCode = fl.callsign.startsWith('N') ? null : fl.callsign.substring(0, 3).toUpperCase();
            fl.airline_code = airlineCode;
            fl.airline_name = (airlineDb && airlineDb[airlineCode]) ? (airlineDb[airlineCode].name || airlineDb[airlineCode]) : '';
            // Enrich each flight with manufacturer and body type using the types DB
            try {
                const typeInfo = aircraftTypesDB.lookup(fl.type);
                if (typeInfo) {
                    fl.manufacturer = typeInfo.manufacturer;
                    fl.bodyType = typeInfo.bodyType;
                    if (!fl.aircraft_model) {
                        fl.aircraft_model = typeInfo.model;
                    }
                }
            } catch (err) {
                // continue if type DB not available
            }
        }
        
        // Save hourly files for each hour represented in the flights
        // This ensures flights from historical data are persisted properly
        const flightsByHour = {};
        
        for (const fl of [...flights, ...activeFlights]) {
            const flightDate = new Date(fl.start_ts);
            const flYear = flightDate.getUTCFullYear();
            const flMonth = (flightDate.getUTCMonth() + 1).toString().padStart(2, '0');
            const flDay = flightDate.getUTCDate().toString().padStart(2, '0');
            const flHour = flightDate.getUTCHours().toString().padStart(2, '0');
            const hourlyKey = `flights/hourly/flights_${flYear}${flMonth}${flDay}_${flHour}00.json`;
            
            if (!flightsByHour[hourlyKey]) flightsByHour[hourlyKey] = [];
            flightsByHour[hourlyKey].push(fl);
        }
        
        // Save each hour's flights
        for (const [hourlyKey, hourlyFlights] of Object.entries(flightsByHour)) {
            if (hourlyFlights.length > 0) {
                await saveFlightsToS3(hourlyFlights, hourlyKey);
                logger.info(`Saved ${hourlyFlights.length} flights to hourly file: ${hourlyKey}`);
            }
        }
        
        // Check if we need to write daily file (once per day at hour rollover)
        const nowDate = new Date();
        const year = nowDate.getUTCFullYear();
        const month = (nowDate.getUTCMonth() + 1).toString().padStart(2, '0');
        const day = nowDate.getUTCDate().toString().padStart(2, '0');
        
        const lastDailyFile = path.join(ROOT_DIR, '.last-daily-flight-build');
        const todayDateStr = `${year}${month}${day}`;
        let shouldBuildDaily = false;
        
        try {
            if (fs.existsSync(lastDailyFile)) {
                const lastDate = await fs.promises.readFile(lastDailyFile, 'utf8');
                shouldBuildDaily = lastDate.trim() !== todayDateStr;
            } else {
                shouldBuildDaily = true;
            }
        } catch (err) {
            shouldBuildDaily = true;
        }
        
        if (shouldBuildDaily) {
            // Build daily file for yesterday (complete day)
            const now = Date.now();
            const yesterday = new Date(now - (24 * 60 * 60 * 1000));
            const yYear = yesterday.getUTCFullYear();
            const yMonth = (yesterday.getUTCMonth() + 1).toString().padStart(2, '0');
            const yDay = yesterday.getUTCDate().toString().padStart(2, '0');
            
            const dayStart = new Date(Date.UTC(yYear, yesterday.getUTCMonth(), yesterday.getUTCDate(), 0)).getTime();
            const dayEnd = dayStart + (24 * 60 * 60 * 1000);
            
            const dailyFlights = [...flights, ...activeFlights].filter(fl => {
                return fl.start_ts >= dayStart && fl.start_ts < dayEnd;
            });
            
            if (dailyFlights.length > 0) {
                const dailyKey = `flights/daily/flights_${yYear}${yMonth}${yDay}.json`;
                await saveFlightsToS3(dailyFlights, dailyKey);
                logger.info(`Saved ${dailyFlights.length} flights to daily file: ${dailyKey}`);
            }
            
            await fs.promises.writeFile(lastDailyFile, todayDateStr, 'utf8');
        }
        
        // Save to local CSV files (backward compatibility)
        const completedPath = path.join(ROOT_DIR, 'flights.csv');
        const activePath = path.join(ROOT_DIR, 'active_flights.csv');
        
        await writeFlightsCSV(flights, completedPath);
        await writeFlightsCSV(activeFlights, activePath);
        
        logger.info(`Built ${flights.length} completed flights, ${activeFlights.length} active flights`);
        
    } catch (error) {
        logger.error('Error building flights from S3:', error);
    }
}

function summarizeFlightData(recs) {
    if (!recs || recs.length === 0) return null;

    const start = recs[0];
    const end = recs[recs.length - 1];
    const maxAlt = recs.map(r => r.alt).filter(a => a != null).reduce((m, v) => Math.max(m, v), null);
    const maxSpd = recs.map(r => r.spd).filter(s => s != null).reduce((m, v) => Math.max(m, v), null);

    // Helper to find the most common non-empty value in an array
    const mostCommon = (arr) => {
        if (!arr.length) return '';
        const counts = arr.reduce((acc, val) => {
            acc[val] = (acc[val] || 0) + 1;
            return acc;
        }, {});
        return Object.keys(counts).reduce((a, b) => counts[a] > counts[b] ? a : b);
    };

    const callsign = mostCommon(recs.map(r => r.ident).filter(Boolean));
    
    // Lookup aircraft in OpenSky database for registration and type
    const aircraftData = aircraftDB.lookup(start.hex);
    
    const registration = mostCommon(recs.map(r => r.registration).filter(Boolean)) 
        || aircraftData?.registration 
        || registration_from_hexid(start.hex) 
        || 'N/A';
    
    const airline = mostCommon(recs.map(r => r.airline).filter(Boolean));
    
    const type = mostCommon(recs.map(r => r.type).filter(Boolean)) 
        || aircraftData?.typecode 
        || 'N/A';
    const typeInfo = aircraftTypesDB.lookup(type);
    const manufacturer = typeInfo?.manufacturer || null;
    const bodyType = typeInfo?.bodyType || null;
    const fullModel = typeInfo?.model || aircraftData?.model || null;

    // Find a distinct end position if we have multiple records with different coordinates
    let endForCoords = end;
    if (recs.length > 1) {
        for (let i = recs.length - 1; i >= 0; i--) {
            if (recs[i].lat !== start.lat || recs[i].lon !== start.lon) {
                endForCoords = recs[i];
                break;
            }
        }
    }
    
    // Compute slant range from receiver to start/end positions
    let slant_start = null, slant_end = null;
    if (receiver_lat && receiver_lon && start.lat && start.lon && start.alt) {
        const horiz_start = calculate_distance(receiver_lat, receiver_lon, start.lat, start.lon);
        slant_start = calculate_slant_distance(horiz_start, start.alt);
    }
    if (receiver_lat && receiver_lon && endForCoords.lat && endForCoords.lon && endForCoords.alt) {
        const horiz_end = calculate_distance(receiver_lat, receiver_lon, endForCoords.lat, endForCoords.lon);
        slant_end = calculate_slant_distance(horiz_end, endForCoords.alt);
    }
    return {
        icao: start.hex,
        callsign,
        registration,
        airline,
        type,
        start_time: new Date(start.ts).toISOString(),
        end_time: new Date(end.ts).toISOString(),
        start_ts: start.ts,
        end_ts: end.ts,
        start_lat: start.lat,
        start_lon: start.lon,
        end_lat: endForCoords.lat,
        end_lon: endForCoords.lon,
        max_alt_ft: maxAlt,
        max_speed_kt: maxSpd,
        reports: recs.length,
        slant_range_start: slant_start,
        slant_range_end: slant_end,
        aircraft_model: fullModel || null,
        manufacturer: manufacturer,
        bodyType: bodyType
    };
}

async function writeFlightsCSV(flights, filePath) {
    const headers = ['ICAO', 'Callsign', 'Registration', 'Start_Time', 'End_Time', 'Duration_min', 
                     'Start_Lat', 'Start_Lon', 'End_Lat', 'End_Lon', 'Max_Alt_ft', 'Max_Speed_kt', 'Reports', 
                     'Airline_Code', 'Airline_Name', 'Manufacturer', 'BodyType'];
    
    const rows = flights.map(fl => {
        const duration = ((fl.end_ts - fl.start_ts) / 60000).toFixed(2);
        return [
            fl.icao,
            fl.callsign,
            fl.registration,
            fl.start_time,
            fl.end_time,
            duration,
            fl.start_lat,
            fl.start_lon,
            fl.end_lat,
            fl.end_lon,
            fl.max_alt_ft || '',
            fl.max_speed_kt || '',
            fl.reports,
            fl.airline_code || '',
            fl.airline_name || '',
            fl.manufacturer || '',
            fl.bodyType || ''
        ].join(',');
    });
    
    const csv = [headers.join(','), ...rows].join('\n');
    await fs.promises.writeFile(filePath, csv, 'utf8');
}

async function saveFlightsToS3(flights, key) {
    try {
        const flightsData = flights.map(fl => ({
            icao: fl.icao,
            callsign: fl.callsign,
            registration: fl.registration,
            type: fl.type,
            start_time: fl.start_time,
            end_time: fl.end_time,
            duration_min: ((fl.end_ts - fl.start_ts) / 60000).toFixed(2),
            start_lat: fl.start_lat,
            start_lon: fl.start_lon,
            end_lat: fl.end_lat,
            end_lon: fl.end_lon,
            max_alt_ft: fl.max_alt_ft,
            max_speed_kt: fl.max_speed_kt,
            reports: fl.reports,
            airline_code: fl.airline_code,
            airline_name: fl.airline_name,
            manufacturer: fl.manufacturer || null,
            aircraft_model: fl.aircraft_model || null,
            bodyType: fl.bodyType || null,
            slant_range_start: fl.slant_range_start !== undefined ? fl.slant_range_start : null,
            slant_range_end: fl.slant_range_end !== undefined ? fl.slant_range_end : null
        }));
        
        const command = new PutObjectCommand({
            Bucket: WRITE_BUCKET_NAME,
            Key: key,
            Body: JSON.stringify(flightsData, null, 2),
            ContentType: 'application/json'
        });
        
        await s3.send(command);
        globalCache.s3Writes = (globalCache.s3Writes || 0) + 1;
        globalCache.lastWrite = Date.now();
        logger.info(`✓ Saved ${flights.length} flights to S3: ${WRITE_BUCKET_NAME}/${key}`);
    } catch (error) {
        globalCache.s3Errors = (globalCache.s3Errors || 0) + 1;
        logger.error(`Failed to save flights to S3 key ${key}:`, error.message);
    }
}

module.exports = { init, setReceiver, takeCounters, buildHourlyPositionsFromS3, buildFlightsFromS3, summarizeFlightData };
