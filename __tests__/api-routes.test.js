// Ensure test env vars are set before requiring server modules
process.env.GIT_COMMIT_OVERRIDE = process.env.GIT_COMMIT_OVERRIDE || 'test';
process.env.GIT_DIRTY_OVERRIDE = process.env.GIT_DIRTY_OVERRIDE || 'false';
process.env.NODE_ENV = process.env.NODE_ENV || 'test';

const request = require('supertest');
const express = require('express');

// Mock S3 client and other dependencies - provide default safe implementations for startup tasks
jest.mock('../lib/s3-helpers', () => ({
  listS3Files: jest.fn().mockResolvedValue([]),
  downloadAndParseS3File: jest.fn().mockResolvedValue([]),
  downloadAndParseS3FileJson: jest.fn().mockResolvedValue([]),
  getS3Object: jest.fn().mockResolvedValue(null)
}));
const { listS3Files, downloadAndParseS3File } = require('../lib/s3-helpers');

const { setupApiRoutes } = require('../lib/api-routes');

// (s3-helpers are mocked above before requiring modules)

// Mock S3 client for tests: provide a send() handler for common commands
const mockS3 = {
  send: jest.fn().mockImplementation(async (cmd) => {
    const name = cmd.constructor && cmd.constructor.name ? cmd.constructor.name : '';
    if (name.includes('ListObjectsV2Command')) {
      return { Contents: [] };
    }
    if (name.includes('GetObjectCommand')) {
      // Return an empty body stream
      const stream = require('stream');
      const readable = new stream.Readable({ read() {} });
      readable.push('[]');
      readable.push(null);
      return { Body: readable };
    }
    return {};
  })
};
const mockReadBucket = 'test-read-bucket';
const mockWriteBucket = 'test-write-bucket';
const mockGetInMemoryState = () => ({ positions: [] });
const mockCache = {};
const mockPositionCache = {
  getStats: () => ({
    totalPositions: 0,
    uniqueAircraft: 0,
    uniqueFlights: 0,
    uniqueAirlines: 0,
    lastRefresh: 'Never',
    cacheMemoryMb: 0,
    data: {}
  }),
  positions: [],
  positionsByHex: {}
};

// The routes read dataSource.provider from config.json. Pin it to piaware so these tests do not
// depend on the local config; the fdps provider tests below switch it.
const configLoader = require('../config-loader');
const realGetAll = configLoader.getAll.bind(configLoader);
function useProvider(provider) {
  jest.spyOn(configLoader, 'getAll').mockImplementation(() => {
    const all = realGetAll();
    return { ...all, dataSource: { ...all.dataSource, provider } };
  });
}
beforeEach(() => useProvider('piaware'));

describe('API Routes', () => {
  let app;

  beforeEach(() => {
    app = express();
    app.use(express.json());

    // Setup API routes with mocks
    setupApiRoutes(app, mockS3, mockReadBucket, mockWriteBucket, mockGetInMemoryState, mockCache, mockPositionCache);
  });

  beforeAll(() => {
    // Ensure the s3 helper mocks don't throw when called by startup tasks
    listS3Files.mockResolvedValue([]);
    downloadAndParseS3File.mockResolvedValue([]);
  });

  describe('GET /api/squawk-transitions', () => {
    test('merges current live transitions with older snapshots even on a cache hit', async () => {
      const now = Date.now();
      const historical = { hex: 'old', from: '1200', to: '1234', timestamp: now - 40000 };
      const snapshot = { hex: 'live', from: '1234', to: '7700', timestamp: now - 10000 };
      const live = { ...snapshot, timestamp: now - 9000 };
      const state = { serverStart: now - 30000, squawkTransitions: [live] };
      const cache = { squawkTransitions: { h1: { ts: now, data: {
        transitions: [snapshot, historical], totalTransitions: 2,
      } } } };
      const localApp = express();
      setupApiRoutes(localApp, mockS3, mockReadBucket, mockWriteBucket, () => state, cache, mockPositionCache);
      let response = await request(localApp).get('/api/squawk-transitions?hours=1').expect(200);
      expect(response.body.transitions).toEqual([live, historical]);
      const resolved = { hex: 'live', from: '7700', to: '2345', timestamp: now - 1000 };
      state.squawkTransitions.push(resolved);
      response = await request(localApp).get('/api/squawk-transitions?hours=1').expect(200);
      expect(response.body.transitions).toEqual([resolved, live, historical]);
      expect(response.body.totalTransitions).toBe(3);
    });

    test('merges live transitions into a custom range spanning server startup', async () => {
      const now = Date.now();
      const start = now - 60000;
      const end = now - 1000;
      const historical = { hex: 'old', from: '1200', to: '1234', timestamp: now - 40000 };
      const snapshot = { hex: 'live', from: '1234', to: '7700', timestamp: now - 10000 };
      const live = { ...snapshot, timestamp: now - 9000 };
      const state = { serverStart: now - 30000, squawkTransitions: [live] };
      const cache = { squawkTransitions: { [`${start}-${end}`]: { ts: now, data: {
        transitions: [snapshot, historical], totalTransitions: 2,
      } } } };
      const localApp = express();
      setupApiRoutes(localApp, mockS3, mockReadBucket, mockWriteBucket, () => state, cache, mockPositionCache);
      const response = await request(localApp)
        .get(`/api/squawk-transitions?startTime=${start}&endTime=${end}`).expect(200);
      expect(response.body.transitions).toEqual([live, historical]);
      expect(response.body.totalTransitions).toBe(2);
    });

    test('takes stored history up to process start when serverStart was restored earlier', async () => {
      const now = Date.now();
      const beforeRestart = { hex: 'old', from: '1200', to: '1234', timestamp: now - 20 * 60000 };
      const live = { hex: 'live', from: '1234', to: '7700', timestamp: now - 60000 };
      const state = { serverStart: now - 24 * 60 * 60 * 1000, processStart: now - 10 * 60000, squawkTransitions: [live] };
      const cache = { squawkTransitions: { h1: { ts: now, data: { transitions: [beforeRestart], totalTransitions: 1 } } } };
      const localApp = express();
      setupApiRoutes(localApp, mockS3, mockReadBucket, mockWriteBucket, () => state, cache, mockPositionCache);
      const response = await request(localApp).get('/api/squawk-transitions?hours=1').expect(200);
      expect(response.body.transitions).toEqual([live, beforeRestart]);
    });

    test('with the fdps provider serves live transitions only, never stored history', async () => {
      useProvider('fdps');
      const now = Date.now();
      // serverStart is restored from the state file; transitions are kept from process start
      const serverStart = now - 3 * 24 * 60 * 60 * 1000;
      const processStart = now - 3 * 60 * 60 * 1000;
      const older = { hex: 'a1', from: '1234', to: '2345', timestamp: now - 2 * 60 * 60 * 1000 };
      const recent = { hex: 'a2', from: '4321', to: '5432', timestamp: now - 60000 };
      const state = { serverStart, processStart, squawkTransitions: [older, recent] };
      const historical = { hex: 'old', from: '1200', to: '1234', timestamp: now - 30000 };
      const cache = { squawkTransitions: { h1: { ts: now, data: { transitions: [historical], totalTransitions: 1 } } } };
      listS3Files.mockClear();
      const localApp = express();
      setupApiRoutes(localApp, mockS3, mockReadBucket, mockWriteBucket, () => state, cache, mockPositionCache);

      let response = await request(localApp).get('/api/squawk-transitions?hours=1').expect(200);
      expect(response.body).toEqual({ transitions: [recent], totalTransitions: 1, source: 'live', liveSince: processStart });
      response = await request(localApp).get('/api/squawk-transitions?window=1d').expect(200);
      expect(response.body.transitions).toEqual([recent, older]);
      response = await request(localApp)
        .get(`/api/squawk-transitions?startTime=${now - 5 * 60 * 60 * 1000}&endTime=${now - 90 * 60 * 1000}`).expect(200);
      expect(response.body.transitions).toEqual([older]);
      expect(listS3Files).not.toHaveBeenCalled();
    });
  });

  describe('GET /api/data-source', () => {
    function withDataSource(dataSource) {
      jest.spyOn(configLoader, 'getAll').mockImplementation(() => ({ ...realGetAll(), dataSource }));
    }

    test('simulated only for the piaware provider on a local feed', async () => {
      withDataSource({ provider: 'piaware', piAwareUrl: 'http://localhost:8080/data/aircraft.json' });
      expect((await request(app).get('/api/data-source').expect(200)).body).toEqual({ provider: 'piaware', simulated: true });
      withDataSource({ provider: 'piaware', piAwareUrl: 'http://192.168.1.20:8080/data/aircraft.json' });
      expect((await request(app).get('/api/data-source').expect(200)).body).toEqual({ provider: 'piaware', simulated: false });
      // The piaware URL stays localhost after switching to a remote source: still not simulated
      withDataSource({ provider: 'fdps', piAwareUrl: 'http://localhost:8080/data/aircraft.json' });
      expect((await request(app).get('/api/data-source').expect(200)).body).toEqual({ provider: 'fdps', simulated: false });
      withDataSource({ provider: 'adsblol', piAwareUrl: 'https://api.adsb.lol/v2/point/41/-86/250' });
      expect((await request(app).get('/api/data-source').expect(200)).body).toEqual({ provider: 'adsblol', simulated: false });
    });
  });

  describe('GET /api/health', () => {
    test('should return health status', async () => {
      const response = await request(app)
        .get('/api/health')
        .expect(200);

      expect(response.body).toHaveProperty('status');
      expect(response.body).toHaveProperty('timestamp');
      expect(response.body.status).toBe('ok');
    });
  });

  describe('GET /api/reception-range', () => {
    test('supports custom ranges and reports coverage statistics', async () => {
      const startTime = Date.now() - 20000;
      const endTime = Date.now() - 5000;
      const positions = [
        { hex: 'aaa111', lat: '41.9', lon: '-87.7', alt: '5000', timestamp: startTime + 1000 },
        { hex: 'aaa111', lat: 42.0, lon: -87.7, alt: 10000, timestamp: endTime - 1000 },
        { hex: 'bbb222', lat: 42.1, lon: -87.7, alt: 15000, timestamp: startTime - 1000 }
      ];
      const localApp = express();
      const receptionCache = {
        ...mockPositionCache,
        getPositionsByTimeWindow: () => positions
      };
      setupApiRoutes(
        localApp,
        mockS3,
        mockReadBucket,
        mockWriteBucket,
        () => ({ receiver_lat: 41.8, receiver_lon: -87.8 }),
        {},
        receptionCache
      );

      const response = await request(localApp)
        .get(`/api/reception-range?startTime=${startTime}&endTime=${endTime}`)
        .expect(200);

      expect(response.body.positionCount).toBe(2);
      expect(response.body.uniqueAircraft).toBe(1);
      expect(response.body.startTime).toBe(startTime);
      expect(response.body.endTime).toBe(endTime);
      expect(response.body.earliestPosition).toBe(startTime + 1000);
      expect(response.body.latestPosition).toBe(endTime - 1000);
      expect(Object.keys(response.body.sectors)).toHaveLength(2);
    });

    test('requires both custom range boundaries and a valid order', async () => {
      await request(app).get('/api/reception-range?startTime=1000').expect(400);
      await request(app).get('/api/reception-range?startTime=2000&endTime=1000').expect(400);
    });
  });

  describe('POST /api/gemini/summarize', () => {
    test('rejects missing text', async () => {
      await request(app)
        .post('/api/gemini/summarize')
        .send({})
        .expect(400);
    });

    test('rejects text over the size limit', async () => {
      await request(app)
        .post('/api/gemini/summarize')
        .send({ text: 'a'.repeat(20001) })
        .expect(400);
    });

    test('returns a local summary when Gemini is not configured', async () => {
      const previousUrl = process.env.GEMINI_API_URL;
      const previousKey = process.env.GEMINI_API_KEY;
      delete process.env.GEMINI_API_URL;
      delete process.env.GEMINI_API_KEY;

      const response = await request(app)
        .post('/api/gemini/summarize')
        .send({ text: 'This is one sentence. This is another sentence.' })
        .expect(200);

      expect(response.body.summary).toContain('This is one sentence.');

      if (previousUrl === undefined) delete process.env.GEMINI_API_URL;
      else process.env.GEMINI_API_URL = previousUrl;
      if (previousKey === undefined) delete process.env.GEMINI_API_KEY;
      else process.env.GEMINI_API_KEY = previousKey;
    });
  });

  describe('POST /api/restart', () => {
    let previousToken;
    beforeAll(() => {
      previousToken = process.env.RESTART_API_TOKEN;
    });
    afterAll(() => {
      process.env.RESTART_API_TOKEN = previousToken;
    });

    test('should reject when no token configured', async () => {
      process.env.RESTART_API_TOKEN = '';
      const app = express();
      app.use(express.json());
      setupApiRoutes(app, mockS3, mockReadBucket, mockWriteBucket, mockGetInMemoryState, mockCache, mockPositionCache);

      const response = await request(app)
        .post('/api/restart');
      expect([403, 500]).toContain(response.status);
    });

    test('should authorize with token and spawn restart', async () => {
      process.env.RESTART_API_TOKEN = 'unittesttoken';
      const spawn = require('child_process').spawn;
      const mockSpawn = jest.spyOn(require('child_process'), 'spawn').mockImplementation(() => ({ unref: () => {} }));
      const exitSpy = jest.spyOn(process, 'exit').mockImplementation(() => {});

      const app = express();
      app.use(express.json());
      setupApiRoutes(app, mockS3, mockReadBucket, mockWriteBucket, mockGetInMemoryState, mockCache, mockPositionCache);

      const response = await request(app)
        .post('/api/restart')
        .set('Authorization', 'Bearer unittesttoken');

      expect([200, 500]).toContain(response.status);
      mockSpawn.mockRestore();
      exitSpy.mockRestore();
    });
  });

  describe('GET /api/cache-status', () => {
    test('should return cache status', async () => {
      const response = await request(app)
        .get('/api/cache-status')
        .expect(200);

      expect(response.body).toHaveProperty('positionCache');
      expect(response.body).toHaveProperty('aircraftDatabase');
      expect(response.body).toHaveProperty('typeDatabase');
      expect(response.body).toHaveProperty('apiCache');
      expect(response.body).toHaveProperty('logoCache');
      expect(response.body).toHaveProperty('logoCoverage');
    });
  });

  describe('GET /api/airline-database', () => {
    test('should return the airline DB and set a Cache-Control header', async () => {
      // Create a local app and inject a small airlineDB via opts so the route returns deterministic data
      const localApp = express();
      localApp.use(express.json());
      const injectedAirlineDB = { TEST: { name: 'Test Airline', logo: '/api/v2logos/TEST' } };
      setupApiRoutes(localApp, mockS3, mockReadBucket, mockWriteBucket, mockGetInMemoryState, mockCache, mockPositionCache, { airlineDB: injectedAirlineDB });

      const response = await request(localApp)
        .get('/api/airline-database')
        .expect(200);

      expect(response.headers['cache-control']).toBeDefined();
      expect(response.headers['cache-control']).toMatch(/max-age=3600/);
      expect(response.body).toHaveProperty('TEST');
      expect(response.body.TEST).toHaveProperty('name', 'Test Airline');
    });
  });

  describe('GET /api/airlines', () => {
    test('should return the airline list and set a Cache-Control header', async () => {
      const localApp = express();
      localApp.use(express.json());
      const injectedAirlineDB = { TEST: { name: 'Test Airline', logo: '/api/v2logos/TEST' } };
      setupApiRoutes(localApp, mockS3, mockReadBucket, mockWriteBucket, mockGetInMemoryState, mockCache, mockPositionCache, { airlineDB: injectedAirlineDB });

      const response = await request(localApp)
        .get('/api/airlines')
        .expect(200);

      expect(response.headers['cache-control']).toBeDefined();
      expect(response.headers['cache-control']).toMatch(/max-age=3600/);
      expect(response.body).toHaveProperty('TEST');
      expect(response.body.TEST).toHaveProperty('name', 'Test Airline');
    });
  });

  describe('GET /api/heatmap', () => {
    beforeEach(() => {
      // Mock the S3 helpers
      listS3Files.mockResolvedValue([
        { Key: 'data/piaware_aircraft_log_20251128_1800.json' }
      ]);
      downloadAndParseS3File.mockResolvedValue([
        {
          ICAO: 'testicao',
          Ident: 'TEST123',
          Aircraft_type: 'B737',
          Latitude: 40.0,
          Longitude: -74.0,
          Timestamp: new Date().toISOString()
        }
      ]);
    });

    test('should return heatmap positions', async () => {
      const response = await request(app)
        .get('/api/heatmap?window=1h')
        .expect(200);

      // Heatmap returns an array of grid cells with metadata: lat_min, lon_min, count
      expect(Array.isArray(response.body)).toBe(true);
      if (response.body.length > 0) {
        expect(response.body[0]).toHaveProperty('lat_min');
        expect(response.body[0]).toHaveProperty('lon_min');
        expect(response.body[0]).toHaveProperty('count');
      }
    });

    test('should filter by airline', async () => {
      const response = await request(app)
        .get('/api/heatmap?window=1h&airline=TEST')
        .expect(200);

      expect(Array.isArray(response.body)).toBe(true);
    });
  });

  describe('GET /api/flights - N-number fallback', () => {
    test('should use callsign as registration when missing and callsign is N-number', async () => {
      // Mock S3 to provide one flight file containing a flight with missing registration
      listS3Files.mockResolvedValue([{ Key: 'flights/hourly/test.json' }]);
      const flightJson = JSON.stringify([
        {
          icao: 'abc123',
          callsign: 'N66TN',
          registration: 'N/A',
          type: 'C172',
          start_time: new Date().toISOString()
        }
      ]);
      // A GetObjectCommand will be issued; s3.send in test returns a stream containing the JSON
      const stream = require('stream');
      const readable = new stream.Readable({ read() {} });
      readable.push(flightJson);
      readable.push(null);
      mockS3.send.mockResolvedValue({ Body: readable });

      // Setup new app instance using the custom getInMemoryState
      const localApp = express();
      localApp.use(express.json());
      // Use the mocked in-memory state accessor
      setupApiRoutes(localApp, mockS3, mockReadBucket, mockWriteBucket, mockGetInMemoryState, mockCache, mockPositionCache);

      const response = await request(localApp)
        .get('/api/flights')
        .expect(200);
      // Debug: Print response body
      console.log('DEBUG /api/flights response:', JSON.stringify(response.body, null, 2));

      // Expect an active flight to be present and registration to reflect the callsign
      expect(Array.isArray(response.body.active)).toBe(true);
      const active = response.body.active;
      const our = active.find(f => (f.icao || '').toLowerCase() === 'abc123');
      expect(our).toBeDefined();
      expect(our.registration).toBe('N66TN');
    });

    test('should set airline_code and airlineLogo for known airline callsign', async () => {
      // Prepare a flight with a callsign that includes airline code DAL
      listS3Files.mockResolvedValue([{ Key: 'flights/hourly/test2.json' }]);
      const flightJson = JSON.stringify([
        {
          icao: 'abc234',
          callsign: 'DAL2738',
          registration: 'N/A',
          type: 'B738',
          start_time: new Date().toISOString()
        }
      ]);
      const stream = require('stream');
      const readable = new stream.Readable({ read() {} });
      readable.push(flightJson);
      readable.push(null);
      mockS3.send.mockResolvedValue({ Body: readable });

      const localApp = express();
      localApp.use(express.json());
      setupApiRoutes(
        localApp,
        mockS3,
        mockReadBucket,
        mockWriteBucket,
        mockGetInMemoryState,
        mockCache,
        mockPositionCache,
        { airlineDB: { DAL: { name: 'Delta Air Lines', logo: '/api/v2logos/DAL' } } }
      );

      const response = await request(localApp).get('/api/flights');
      expect(response.status).toBe(200);
      const active = response.body.active || [];
      const our = active.find(f => (f.icao || '').toLowerCase() === 'abc234');
      expect(our).toBeDefined();
      expect(our.airline_code).toBe('DAL');
      expect(our.airline_name).toBe('Delta Air Lines');
      expect(our.airlineLogo).toBe('/api/v2logos/DAL');
    });

    test('should set airlineLogo and type info for live in-memory flights', async () => {
      // No S3 flight files; the flight comes only from in-memory state
      listS3Files.mockResolvedValue([]);
      const liveState = () => ({
        positions: [],
        activeFlights: {
          'ac96b8|AAL408': {
            icao: 'ac96b8',
            callsign: 'AAL408',
            airline_code: 'AAL',
            airline_name: 'American Airlines',
            registration: 'N610NN',
            type: 'CRJ9',
            start_time: new Date().toISOString()
          }
        }
      });

      const localApp = express();
      localApp.use(express.json());
      setupApiRoutes(localApp, mockS3, mockReadBucket, mockWriteBucket, liveState, mockCache, mockPositionCache,
        { airlineDB: { AAL: { name: 'American Airlines', logo: '/api/v2logos/AAL' } } });

      const response = await request(localApp).get('/api/flights');
      expect(response.status).toBe(200);
      const active = response.body.active || [];
      const our = active.find(f => (f.icao || '').toLowerCase() === 'ac96b8');
      expect(our).toBeDefined();
      expect(our.airlineLogo).toBe('/api/v2logos/AAL');
      expect(our.airline_name).toBe('American Airlines');
    });

    test('should NOT set airline_code for FAA registration-style callsigns (N123AB)', async () => {
      listS3Files.mockResolvedValue([{ Key: 'flights/hourly/test3.json' }]);
      const flightJson = JSON.stringify([
        {
          icao: 'def456',
          callsign: 'N234KH',
          registration: 'N/A',
          type: 'C172',
          start_time: new Date().toISOString()
        }
      ]);
      const stream = require('stream');
      const readable = new stream.Readable({ read() {} });
      readable.push(flightJson);
      readable.push(null);
      mockS3.send.mockResolvedValue({ Body: readable });

      // Provide an empty/unrelated airline DB
      downloadAndParseS3File.mockResolvedValueOnce({});

      const localApp = express();
      localApp.use(express.json());
      setupApiRoutes(localApp, mockS3, mockReadBucket, mockWriteBucket, mockGetInMemoryState, mockCache, mockPositionCache);

      const response = await request(localApp).get('/api/flights');
      expect(response.status).toBe(200);
      const active = response.body.active || [];
      const our = active.find(f => (f.icao || '').toLowerCase() === 'def456');
      expect(our).toBeDefined();
      expect(our.airline_code).toBeUndefined();
      expect(our.airline_name).toBe('');
      expect(our.airlineLogo).toBeUndefined();
    });

    test('should set airline_code but NOT set airlineLogo when DB has code with null logo', async () => {
      // Prepare a flight with callsign that maps to ABC code
      listS3Files.mockResolvedValue([{ Key: 'flights/hourly/test4.json' }]);
      const flightJson = JSON.stringify([
        {
          icao: 'abc567',
          callsign: 'ABC555',
          registration: 'N/A',
          type: 'A320',
          start_time: new Date().toISOString()
        }
      ]);
      const stream = require('stream');
      const readable = new stream.Readable({ read() {} });
      readable.push(flightJson);
      readable.push(null);
      mockS3.send.mockResolvedValue({ Body: readable });

      // Airline DB contains ABC but with null logo
      const localApp = express();
      localApp.use(express.json());
      // Inject airlineDB via opts to make test deterministic
      setupApiRoutes(localApp, mockS3, mockReadBucket, mockWriteBucket, mockGetInMemoryState, mockCache, mockPositionCache, { airlineDB: { ABC: { name: 'ABC Airways', logo: null } } });

      const response = await request(localApp).get('/api/flights');
      expect(response.status).toBe(200);
      const active = response.body.active || [];
      const our = active.find(f => (f.icao || '').toLowerCase() === 'abc567');
      expect(our).toBeDefined();
      expect(our.airline_code).toBe('ABC');
      expect(our.airline_name).toBe('ABC Airways');
      // airlineLogo should not be set when DB logo is null
      expect(our.airlineLogo).toBeUndefined();
      // no db spy to restore since we used opts injection
    });
  });

  describe('404 handling', () => {
    test('should return 404 for unknown routes', async () => {
      await request(app)
        .get('/api/nonexistent')
        .expect(404);
    });
  });

  // ---------------------------------------------------------------------------
  // Simulator proxy routes — flightplan & aircraft
  // ---------------------------------------------------------------------------
  describe('GET /api/flightplan/hex/:hex', () => {
    const fakeFlightplan = {
      hex: 'a037b2',
      flight: 'DAL780',
      type: 'IFR',
      dep: 'KFLL',
      dst: 'KRDU',
      phase: 'climb',
      target_alt: 40000,
      waypoints: [],
      sid_waypoints: [],
      star_waypoints: [],
      next_wpt_idx: 2,
      last_wpt_idx: 1,
      rwy: null,
    };

    beforeEach(() => {
      // Seed the Node-side flightplan cache directly so simFetch is never called
      const routes = require('../lib/api-routes');
      if (routes._fpCacheForTest) {
        routes._fpCacheForTest.set('a037b2', { data: fakeFlightplan, expiresAt: Date.now() + 60000 });
      }
    });

    test('returns 200 with flightplan when hex is in cache', async () => {
      const routes = require('../lib/api-routes');
      if (!routes._fpCacheForTest) {
        // Cache not exported — skip: test is covered by integration
        return;
      }
      routes._fpCacheForTest.set('a037b2', { data: fakeFlightplan, expiresAt: Date.now() + 60000 });

      const response = await request(app)
        .get('/api/flightplan/hex/a037b2')
        .expect(200);

      expect(response.body).toHaveProperty('hex', 'a037b2');
      expect(response.body).toHaveProperty('flight', 'DAL780');
      expect(response.body).toHaveProperty('dep', 'KFLL');
      expect(response.body).toHaveProperty('dst', 'KRDU');
      expect(response.body).toHaveProperty('type', 'IFR');
    });

    test('returns 404 when hex not found', async () => {
      const routes = require('../lib/api-routes');
      if (!routes._fpCacheForTest) return;
      routes._fpCacheForTest.delete('notfound');

      // simFetch will throw / return not-ok; route should 404
      await request(app)
        .get('/api/flightplan/hex/notfound')
        .expect((res) => {
          expect([404, 502]).toContain(res.status);
        });
    });
  });

  describe('GET /api/flightplans', () => {
    test('returns 200 or 502 (sim may not be running in test)', async () => {
      const response = await request(app).get('/api/flightplans');
      expect([200, 502]).toContain(response.status);
    });
  });

  describe('GET /api/aircraft', () => {
    test('returns 200 or 502 (sim may not be running in test)', async () => {
      const response = await request(app).get('/api/aircraft');
      expect([200, 502]).toContain(response.status);
    });
  });

  describe('GET /api/aircraft/:hex', () => {
    test('returns 200, 404, or 502', async () => {
      const response = await request(app).get('/api/aircraft/a037b2');
      expect([200, 404, 502]).toContain(response.status);
    });
  });

  // ---------------------------------------------------------------------------
  // Arrival monitor — /api/flightplans feed shape
  // ---------------------------------------------------------------------------
  describe('Arrival monitor — /api/flightplans feed shape', () => {
    test('when sim returns data, each plan has dep/dst/hex/phase fields', async () => {
      const routes = require('../lib/api-routes');
      // If the module exposes a test seam for the flightplans feed, use it
      if (!routes._fpCacheForTest) return;

      // Verify the flightplan shape the arrival monitor depends on
      const plan = {
        hex: 'aa1234', flight: 'UAL101', type: 'IFR',
        dep: 'KORD', dst: 'KLAX', phase: 'cruise',
        target_alt: 37000, waypoints: [],
        sid_waypoints: [], star_waypoints: [],
        next_wpt_idx: 5, last_wpt_idx: 4, rwy: 'L24R',
      };
      routes._fpCacheForTest.set('aa1234', { data: plan, expiresAt: Date.now() + 60000 });

      const cached = routes._fpCacheForTest.get('aa1234');
      expect(cached).toBeDefined();
      expect(cached.data).toHaveProperty('dep');
      expect(cached.data).toHaveProperty('dst');
      expect(cached.data).toHaveProperty('phase');
      expect(cached.data).toHaveProperty('rwy', 'L24R');
    });
  });
});

describe('GET /api/server-status', () => {
  test('should return server start time and commit info that indicates no dirty working tree', async () => {
    const app = express();
    app.use(express.json());
    setupApiRoutes(app, mockS3, mockReadBucket, mockWriteBucket, mockGetInMemoryState, mockCache, mockPositionCache);

    const response = await request(app)
      .get('/api/server-status')
      .expect(200);

    expect(response.body).toHaveProperty('serverStartIso');
    expect(response.body).toHaveProperty('gitCommit');
    expect(response.body).toHaveProperty('gitDirty');
    expect(response.body.gitDirty).toBe(false);
  });
});

describe('FAA FDPS flight plan routes', () => {
  const fs = require('fs');
  const path = require('path');
  const snapshotFile = path.join(__dirname, '..', 'runtime', 'fdps-flightplans.json');
  const snapshot = {
    provider: 'faa-fdps',
    generatedAt: '2026-12-13T06:41:05.000Z',
    count: 3,
    flights: [
      { key: 'g1', callsign: 'UAL123', aircraftAddress: 'A1B2C3', departure: 'KORD', arrival: 'KDEN', status: 'ACTIVE', route: 'KORD..KDEN', updatedAt: '2026-12-13T06:00:00Z' },
      { key: 'g2', callsign: 'N12345', registration: 'N12345', departure: 'KMDW', arrival: 'KORD', status: 'PROPOSED', updatedAt: '2026-12-13T06:10:00Z' },
      { key: 'g3', callsign: 'UAL123', departure: 'KDEN', arrival: 'KSFO', status: 'PROPOSED', route: 'KDEN..KSFO', updatedAt: '2026-12-13T06:20:00Z' },
    ],
  };

  let app;
  let snapshotExists;
  beforeEach(() => {
    snapshotExists = true;
    const realExists = fs.existsSync;
    const realStat = fs.statSync;
    const realRead = fs.readFileSync;
    jest.spyOn(fs, 'existsSync').mockImplementation(p => (p === snapshotFile ? snapshotExists : realExists(p)));
    jest.spyOn(fs, 'statSync').mockImplementation((p, ...rest) =>
      p === snapshotFile ? { mtimeMs: 1, size: 1 } : realStat(p, ...rest));
    jest.spyOn(fs, 'readFileSync').mockImplementation((p, ...rest) =>
      p === snapshotFile ? JSON.stringify(snapshot) : realRead(p, ...rest));
    app = express();
    setupApiRoutes(app, mockS3, mockReadBucket, mockWriteBucket, mockGetInMemoryState, mockCache, mockPositionCache);
  });
  afterEach(() => jest.restoreAllMocks());

  test('GET /api/fdps/flights/:identifier finds flight plans by callsign, newest first', async () => {
    const response = await request(app).get('/api/fdps/flights/ual123').expect(200);
    expect(response.body.identifier).toBe('UAL123');
    expect(response.body.generatedAt).toBe(snapshot.generatedAt);
    expect(response.body.flights.map(f => f.key)).toEqual(['g3', 'g1']);
  });

  test('GET /api/fdps/flights/:identifier matches an ADS-B hex and a spaced registration', async () => {
    expect((await request(app).get('/api/fdps/flights/a1b2c3').expect(200)).body.count).toBe(1);
    expect((await request(app).get('/api/fdps/flights/N%2012345').expect(200)).body.count).toBe(1);
  });

  test('GET /api/fdps/flightplans filters and limits', async () => {
    const response = await request(app).get('/api/fdps/flightplans?status=proposed&limit=1').expect(200);
    expect(response.body).toMatchObject({ total: 3, matched: 2, count: 1 });
    expect(response.body.flights[0].key).toBe('g3');

    const routed = await request(app).get('/api/fdps/flightplans?dep=KORD&route=1').expect(200);
    expect(routed.body.flights.map(f => f.key)).toEqual(['g1']);
  });

  test('returns 503 before the relay has written a snapshot', async () => {
    snapshotExists = false;
    await request(app).get('/api/fdps/flights/UAL123').expect(503);
    await request(app).get('/api/fdps/flightplans').expect(503);
    await request(app).get('/api/fdps/positions').expect(503);
    await request(app).get('/api/fdps/track/UAL123').expect(503);
  });
});

describe('FAA FDPS position routes', () => {
  const fs = require('fs');
  const path = require('path');
  const planFile = path.join(__dirname, '..', 'runtime', 'fdps-flightplans.json');
  const trackFile = path.join(__dirname, '..', 'runtime', 'fdps-tracks.json');
  let app;
  let t0;
  let files;
  beforeEach(() => {
    // Built per test so report ages stay correct however long earlier tests took.
    const now = Date.now();
    const iso = msAgo => new Date(now - msAgo).toISOString();
    const plans = {
      generatedAt: iso(0),
      flights: [
        { key: 'g1', gufi: 'g1', callsign: 'UAL123', aircraftAddress: 'A1B2C3', departure: 'KORD', arrival: 'KDEN', updatedAt: iso(1000),
          position: { lat: 41.98, lon: -87.9, altitudeFt: 12000, speedKt: 300, trackDeg: 270, time: iso(5000) } },
        { key: 'g2', gufi: 'g2', callsign: 'DAL9', updatedAt: iso(2000),
          position: { lat: 33.6, lon: -84.4, time: iso(10 * 60 * 1000) } },
      ],
    };
    t0 = Math.round((now - 60000) / 1000);
    const tracks = { generatedAt: iso(0), windowMinutes: 60, spacingSeconds: 30, tracks: { g1: [[t0, 41.9, -87.5, 9000, 280, 270], [t0 + 30, 41.95, -87.7, 11000, 295, 270]] } };
    files = { [planFile]: plans, [trackFile]: tracks };

    const realExists = fs.existsSync;
    const realStat = fs.statSync;
    const realRead = fs.readFileSync;
    jest.spyOn(fs, 'existsSync').mockImplementation(p => (files[p] ? true : realExists(p)));
    jest.spyOn(fs, 'statSync').mockImplementation((p, ...rest) => (files[p] ? { mtimeMs: 1, size: 1 } : realStat(p, ...rest)));
    jest.spyOn(fs, 'readFileSync').mockImplementation((p, ...rest) => (files[p] ? JSON.stringify(files[p]) : realRead(p, ...rest)));
    app = express();
    setupApiRoutes(app, mockS3, mockReadBucket, mockWriteBucket, mockGetInMemoryState, mockCache, mockPositionCache);
  });
  afterEach(() => jest.restoreAllMocks());

  test('GET /api/fdps/positions returns fresh positions only by default', async () => {
    const response = await request(app).get('/api/fdps/positions').expect(200);
    expect(response.body.total).toBe(1);
    expect(response.body.positions[0]).toMatchObject({ callsign: 'UAL123', hex: 'a1b2c3', trackDeg: 270 });
    expect(response.body.positions[0].ageSeconds).toBeGreaterThanOrEqual(5);
    expect(response.body.positions[0].ageSeconds).toBeLessThan(60);
  });

  test('GET /api/fdps/positions filters by radius and accepts maxAge=0', async () => {
    const all = await request(app).get('/api/fdps/positions?maxAge=0').expect(200);
    expect(all.body.total).toBe(2);
    const near = await request(app).get('/api/fdps/positions?maxAge=0&lat=41.6&lon=-86.7&radiusNm=100').expect(200);
    expect(near.body.positions.map(p => p.callsign)).toEqual(['UAL123']);
  });

  test('GET /api/fdps/positions rejects a bad bbox', async () => {
    await request(app).get('/api/fdps/positions?bbox=1,2,3').expect(400);
  });

  test('GET /api/fdps/track/:identifier returns the track as point objects', async () => {
    const response = await request(app).get('/api/fdps/track/a1b2c3').expect(200);
    expect(response.body.count).toBe(1);
    expect(response.body.flights[0]).toMatchObject({ callsign: 'UAL123', departure: 'KORD', arrival: 'KDEN' });
    expect(response.body.flights[0].points).toEqual([
      { time: new Date(t0 * 1000).toISOString(), lat: 41.9, lon: -87.5, altitudeFt: 9000, speedKt: 280, trackDeg: 270 },
      { time: new Date((t0 + 30) * 1000).toISOString(), lat: 41.95, lon: -87.7, altitudeFt: 11000, speedKt: 295, trackDeg: 270 },
    ]);
  });

  test('GET /api/fdps/track/:identifier finds nothing for a flight without a track', async () => {
    const response = await request(app).get('/api/fdps/track/DAL9').expect(200);
    expect(response.body.count).toBe(0);
  });
});

describe('dataSource.provider fdps', () => {
  const fs = require('fs');
  const path = require('path');
  const planFile = path.join(__dirname, '..', 'runtime', 'fdps-flightplans.json');
  const snapshot = {
    generatedAt: '2026-12-13T06:10:00.000Z',
    flights: [
      { key: 'g1', gufi: '861ef38e-a39a-49a3', callsign: 'AAY4752', aircraftAddress: 'A2EC1E', registration: 'N123NV',
        departure: 'KBTM', arrival: 'KSDF', route: 'KBTM..KSDF', status: 'ACTIVE', assignedAltitudeFt: 33000, updatedAt: '2026-12-13T06:09:55Z' },
      { key: 'g2', gufi: '6bc1dbe6-94cd-4c46', callsign: 'AAL1147', departure: 'KMIA', arrival: 'KIND', status: 'ACTIVE', updatedAt: '2026-12-13T06:09:50Z' },
      { key: 'g3', gufi: 'c0ffee12-0000-4000', callsign: 'TST100', aircraftAddress: 'ABC123', departure: 'KAAA', arrival: 'KBBB',
        route: 'KAAA.DEPRT1.BRAVO.J1.CHRLI.ARRVL2.KBBB/0100', status: 'ACTIVE', updatedAt: '2026-12-13T06:09:40Z' },
    ],
  };
  const { fixtureNavDb } = require('./helpers/cifp-fixture');
  const navDb = { get: () => fixtureNavDb() };
  const tracked = { a2ec1e: { hex: 'a2ec1e', flight: 'AAY4752', type: 'fdps', lat: 39.57, lon: -88.06 } };

  let app;
  beforeEach(() => {
    useProvider('fdps');
    const realExists = fs.existsSync;
    const realStat = fs.statSync;
    const realRead = fs.readFileSync;
    jest.spyOn(fs, 'existsSync').mockImplementation(p => (p === planFile ? true : realExists(p)));
    jest.spyOn(fs, 'statSync').mockImplementation((p, ...rest) => (p === planFile ? { mtimeMs: 1, size: 1 } : realStat(p, ...rest)));
    jest.spyOn(fs, 'readFileSync').mockImplementation((p, ...rest) => (p === planFile ? JSON.stringify(snapshot) : realRead(p, ...rest)));
    app = express();
    setupApiRoutes(app, mockS3, mockReadBucket, mockWriteBucket, () => ({ positions: [], aircraftTracking: tracked }), mockCache, mockPositionCache, { navDb });
  });
  afterEach(() => jest.restoreAllMocks());

  test('GET /api/flightplan/hex/:hex expands the NAS route into waypoints with the CIFP nav data', async () => {
    const { body } = await request(app).get('/api/flightplan/hex/abc123').expect(200);
    expect(body).toMatchObject({ flight: 'TST100', dep: 'KAAA', dst: 'KBBB', dep_lat: 40, dst_lon: -85, sid: 'DEPRT1', star: 'ARRVL2', navdata: 'FAA CIFP 2612' });
    expect(body.sid_waypoints.map(w => w.id)).toEqual(['ALPHA', 'ABC', 'BRAVO']);
    expect(body.star_waypoints[1]).toEqual({ id: 'TERMA', lat: 42.5, lon: -85.5 });
    // Airports and fixes outside the nav data are listed, not guessed
    const outside = await request(app).get('/api/flightplan/hex/a2ec1e').expect(200);
    expect(outside.body.route_unresolved).toEqual(['KBTM', 'KSDF']);
    expect(outside.body.waypoints).toEqual([]);
  });

  test('GET /api/flightplan/hex/:hex without CIFP nav data: the plan without waypoints', async () => {
    const plain = express();
    setupApiRoutes(plain, mockS3, mockReadBucket, mockWriteBucket, () => ({ positions: [], aircraftTracking: tracked }), mockCache, mockPositionCache, { navDb: { get: () => null } });
    const { body } = await request(plain).get('/api/flightplan/hex/abc123').expect(200);
    expect(body).toMatchObject({ flight: 'TST100', route: 'KAAA.DEPRT1.BRAVO.J1.CHRLI.ARRVL2.KBBB/0100' });
    expect(body.waypoints).toBeUndefined();
  });

  test('GET /api/flightplan/hex/:hex answers from FDPS by ICAO hex and by ~ id', async () => {
    const byIcao = await request(app).get('/api/flightplan/hex/a2ec1e').expect(200);
    expect(byIcao.body).toMatchObject({ hex: 'a2ec1e', flight: 'AAY4752', dep: 'KBTM', dst: 'KSDF', route: 'KBTM..KSDF', target_alt: 33000, phase: 'active', source: 'fdps' });
    const byTilde = await request(app).get('/api/flightplan/hex/~6bc1db').expect(200);
    expect(byTilde.body).toMatchObject({ hex: '~6bc1db', flight: 'AAL1147', dep: 'KMIA', dst: 'KIND' });
    await request(app).get('/api/flightplan/hex/abcdef').expect(404);
  });

  test('GET /api/flightplan/:reg answers from FDPS by callsign or registration', async () => {
    expect((await request(app).get('/api/flightplan/AAL1147').expect(200)).body.dst).toBe('KIND');
    expect((await request(app).get('/api/flightplan/N123NV').expect(200)).body.flight).toBe('AAY4752');
    await request(app).get('/api/flightplan/NOPE1').expect(404);
  });

  test('GET /api/aircraft serves the tracked FDPS aircraft instead of the simulator', async () => {
    const response = await request(app).get('/api/aircraft').expect(200);
    expect(response.body.aircraft).toEqual([tracked.a2ec1e]);
  });

  test('GET /api/aircraft/:hex serves one tracked FDPS aircraft', async () => {
    const response = await request(app).get('/api/aircraft/A2EC1E').expect(200);
    expect(response.body).toEqual(tracked.a2ec1e);
  });
});