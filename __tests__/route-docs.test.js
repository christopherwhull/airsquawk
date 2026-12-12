// Self-documenting routes: lib/route-docs.js and the descriptions on real routes
process.env.NODE_ENV = process.env.NODE_ENV || 'test';

const request = require('supertest');
const express = require('express');

jest.mock('../lib/s3-helpers', () => ({
  listS3Files: jest.fn().mockResolvedValue([]),
  downloadAndParseS3File: jest.fn().mockResolvedValue([]),
  downloadAndParseS3FileJson: jest.fn().mockResolvedValue([]),
  getS3Object: jest.fn().mockResolvedValue(null)
}));

const { installRouteDocs, describeRoute, findShadowedRoutes, toOpenApi } = require('../lib/route-docs');
const { setupApiRoutes } = require('../lib/api-routes');
const { setupApiV2 } = require('../lib/api-v2');

// Routes still without a description. This number may only go down: describe
// a route (see lib/route-docs.js) and lower it. A new route must come with a
// description, or this test fails.
const MAX_UNDOCUMENTED = 28;

// Routes that must stay described (the simulator proxies and API v2)
const MUST_DESCRIBE = [
  /^\/api\/sim\//, /^\/api\/v2(\/|$)/, /^\/api\/flightplans?(\/|$)/, /^\/api\/incidents$/,
  /^\/api\/ils$/, /^\/api\/aircraft(\/:[a-z0-9]+)?$/, /^\/api(\/openapi\.json)?$/,
];

function buildApp() {
  const app = express();
  app.use(express.json());
  const mockS3 = { send: jest.fn().mockResolvedValue({ Contents: [] }) };
  const positionCache = {
    getStats: () => ({ totalPositions: 0, uniqueAircraft: 0, uniqueFlights: 0, uniqueAirlines: 0, lastRefresh: 'Never', cacheMemoryMb: 0, data: {} }),
    positions: [], positionsByHex: {},
    getAircraftPositions: () => [], getPositionsByTimeWindow: () => [],
  };
  setupApiRoutes(app, mockS3, 'r', 'w', () => ({ positions: [] }), {}, positionCache);
  const io = { of: () => ({ on() {}, emit() {} }) };
  setupApiV2({ app, io, positionCache, logger: { info() {}, error() {}, warn() {} } });
  return app;
}

describe('route-docs registry', () => {
  test('records the inline description, strips it, and the route still works', async () => {
    const app = express();
    installRouteDocs(app);
    app.get('/x/:id', { summary: 'An x', params: { id: 'the id' }, bogus: 1 }, (req, res) => res.json({ id: req.params.id }));
    app.post('/y', (req, res) => res.json({ ok: true }));
    expect(app.get('env')).toBeDefined();          // settings getter untouched

    const reg = app.locals.routeDocs;
    expect(reg).toHaveLength(2);
    expect(reg[0]).toMatchObject({ method: 'GET', path: '/x/:id', summary: 'An x', documented: true });
    expect(reg[0]).not.toHaveProperty('bogus');
    expect(reg[1]).toMatchObject({ method: 'POST', path: '/y', documented: false });

    const res = await request(app).get('/x/42').expect(200);
    expect(res.body).toEqual({ id: '42' });
  });

  test('installRouteDocs is idempotent and describeRoute fills in a route', () => {
    const app = express();
    const a = installRouteDocs(app);
    expect(installRouteDocs(app)).toBe(a);
    app.get('/z', (req, res) => res.end());
    expect(describeRoute(app, 'get', '/z', { summary: 'Zed' })).toBe(true);
    expect(a[0]).toMatchObject({ summary: 'Zed', documented: true });
    expect(describeRoute(app, 'get', '/nope', { summary: 'x' })).toBe(false);
  });

  test('finds a route hidden by an earlier one, unless that one falls through', () => {
    expect(findShadowedRoutes([
      { method: 'GET', path: '/a/:hex' }, { method: 'GET', path: '/a/:icao24' },
    ])).toEqual([{ earlier: 'GET /a/:hex', later: 'GET /a/:icao24' }]);
    expect(findShadowedRoutes([
      { method: 'GET', path: '/a/:hex', fallthrough: true }, { method: 'GET', path: '/a/:icao24' },
    ])).toEqual([]);
    expect(findShadowedRoutes([
      { method: 'GET', path: '/a/:hex' }, { method: 'POST', path: '/a/:hex' }, { method: 'GET', path: '/a/batch' },
    ])).toEqual([]);
  });

  test('OpenAPI output converts params, query, body and examples', () => {
    const doc = toOpenApi([{
      method: 'POST', path: '/api/t/:icao', summary: 'T', query: { q: 'search' },
      body: { a: 1 }, example: { ok: true }, responses: { 404: 'gone' },
    }], { title: 't', version: '1' });
    const op = doc.paths['/api/t/{icao}'].post;
    expect(doc.openapi).toMatch(/^3\./);
    expect(op.parameters.map(p => `${p.in}:${p.name}`)).toEqual(['path:icao', 'query:q']);
    expect(op.requestBody.content['application/json'].example).toEqual({ a: 1 });
    expect(op.responses[200].content['application/json'].example).toEqual({ ok: true });
    expect(op.responses[404].description).toBe('gone');
  });
});

describe('server routes describe themselves', () => {
  let app;
  beforeAll(() => { app = buildApp(); });

  test('no route is hidden by an earlier one', () => {
    expect(findShadowedRoutes(app.locals.routeDocs)).toEqual([]);
  });

  test('simulator proxies, API v2 and the docs routes are described', () => {
    const missing = app.locals.routeDocs
      .filter(r => MUST_DESCRIBE.some(re => re.test(r.path)) && !r.documented)
      .map(r => `${r.method} ${r.path}`);
    expect(missing).toEqual([]);
  });

  test(`at most ${MAX_UNDOCUMENTED} routes are undocumented (lower the number as routes get described)`, () => {
    const undocumented = app.locals.routeDocs.filter(r => !r.documented).map(r => `${r.method} ${r.path}`);
    expect(undocumented.length).toBeLessThanOrEqual(MAX_UNDOCUMENTED);
  });

  test('GET /api lists the routes', async () => {
    const res = await request(app).get('/api').expect(200);
    expect(res.body.title).toBe('AirSquawk API');
    expect(res.body.count).toBe(app.locals.routeDocs.length);
    expect(res.body.shadowed).toEqual([]);
    const ins = res.body.routes.find(r => r.method === 'POST' && r.path === '/api/sim/flights');
    expect(ins).toMatchObject({ documented: true, tags: ['simulator'] });
    expect(ins.body).toBeDefined();

    const sim = await request(app).get('/api?tag=simulator').expect(200);
    expect(sim.body.routes.length).toBeGreaterThan(5);
    expect(sim.body.routes.every(r => r.tags.includes('simulator'))).toBe(true);
  });

  test('GET /api/openapi.json is an OpenAPI 3 document', async () => {
    const res = await request(app).get('/api/openapi.json').expect(200);
    expect(res.body.openapi).toMatch(/^3\./);
    expect(res.body.paths['/api/sim/runways/{icao}'].get.summary).toMatch(/Runway status/);
    expect(res.body.paths['/api/v2/track/{hex}'].get.parameters.map(p => p.name)).toEqual(['hex', 'minutes']);
  });
});
