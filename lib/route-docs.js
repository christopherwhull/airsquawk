'use strict';
/**
 * Self-documenting routes.
 *
 * installRouteDocs(app) wraps app.get/post/put/patch/delete so a route can
 * carry its description inline, between the path and the handler:
 *
 *   app.get('/api/flightplans', {
 *       summary: 'All simulator flight plans (5 s cache)',
 *       tags: ['simulator'],
 *       query: { fields: 'comma list of keys to keep, max 20' },
 *       example: { now: 0, flightplans: [] },
 *   }, handler);
 *
 * Every route is recorded, described or not, in app.locals.routeDocs.
 * serveRouteDocs(app) adds GET /api (the list as JSON) and
 * GET /api/openapi.json (the same as an OpenAPI 3 document).
 *
 * Description fields (all optional except summary):
 *   summary      one line: what the route does
 *   description  longer notes
 *   tags         grouping, e.g. ['simulator']
 *   params       { name: 'description' } for :path parameters
 *   query        { name: 'description' } for query parameters
 *   body         example request body (POST/PUT/PATCH)
 *   example      example response body
 *   responses    { status: 'description' } for non-200 outcomes
 *   produces     response content type when not JSON, e.g. 'image/png'
 *   fallthrough  true when the handler passes some requests on with next()
 *                to a later route on the same path (see findShadowedRoutes)
 */

const METHODS = ['get', 'post', 'put', 'patch', 'delete'];
const META_KEYS = new Set(['summary', 'description', 'tags', 'params', 'query', 'body',
    'example', 'responses', 'produces', 'fallthrough']);

function isMeta(x) {
    return x !== null && typeof x === 'object' && !Array.isArray(x)
        && typeof x.summary === 'string';
}

function installRouteDocs(app) {
    if (app.locals && Array.isArray(app.locals.routeDocs)) return app.locals.routeDocs;
    const registry = [];
    app.locals.routeDocs = registry;
    for (const m of METHODS) {
        const orig = app[m].bind(app);
        app[m] = function (path, ...rest) {
            // app.get('setting') with one argument reads an Express setting
            if (m === 'get' && rest.length === 0) return orig(path);
            let meta = null;
            if (isMeta(rest[0])) meta = rest.shift();
            if (typeof path === 'string') {
                const entry = { method: m.toUpperCase(), path, documented: !!meta };
                if (meta) {
                    for (const [k, v] of Object.entries(meta)) {
                        if (META_KEYS.has(k)) entry[k] = v;
                    }
                }
                registry.push(entry);
            }
            return orig(path, ...rest);
        };
    }
    return registry;
}

/** Add or replace the description of a route registered without one. */
function describeRoute(app, method, path, meta) {
    const registry = installRouteDocs(app);
    const entry = registry.find(r => r.method === method.toUpperCase() && r.path === path);
    if (!entry) return false;
    for (const [k, v] of Object.entries(meta || {})) {
        if (META_KEYS.has(k)) entry[k] = v;
    }
    entry.documented = typeof entry.summary === 'string';
    return true;
}

/** Normalise a path for overlap checks: every :param becomes ':'. */
function pathShape(path) {
    return path.replace(/:[A-Za-z0-9_]+(\([^)]*\))?\??/g, ':');
}

/**
 * Routes that can never run because an earlier route has the same method and
 * path shape (e.g. /api/aircraft/:hex before /api/aircraft/:icao24), unless
 * the earlier one is marked fallthrough. Returns [{ earlier, later }].
 */
function findShadowedRoutes(registry) {
    const out = [];
    const seen = new Map();
    for (const r of registry) {
        const key = `${r.method} ${pathShape(r.path)}`;
        const prev = seen.get(key);
        if (prev && !prev.fallthrough) out.push({ earlier: `${prev.method} ${prev.path}`, later: `${r.method} ${r.path}` });
        if (!prev || prev.fallthrough) seen.set(key, r);
    }
    return out;
}

function publicEntry(r) {
    const { documented, ...rest } = r;
    return { ...rest, documented };
}

function toOpenApi(registry, info) {
    const paths = {};
    for (const r of registry) {
        if (!r.path.startsWith('/api') && !r.path.startsWith('/tile')) continue;
        const oaPath = r.path.replace(/:([A-Za-z0-9_]+)/g, '{$1}');
        const op = {
            summary: r.summary || '(undocumented)',
            operationId: `${r.method.toLowerCase()}${r.path.replace(/[^A-Za-z0-9]+/g, '_')}`,
        };
        if (r.description) op.description = r.description;
        if (r.tags) op.tags = r.tags;
        const parameters = [];
        for (const m of r.path.matchAll(/:([A-Za-z0-9_]+)/g)) {
            parameters.push({ name: m[1], in: 'path', required: true,
                description: (r.params && r.params[m[1]]) || undefined, schema: { type: 'string' } });
        }
        for (const [name, desc] of Object.entries(r.query || {})) {
            parameters.push({ name, in: 'query', required: false, description: String(desc), schema: { type: 'string' } });
        }
        if (parameters.length) op.parameters = parameters;
        if (r.body !== undefined) {
            op.requestBody = { content: { 'application/json': { example: r.body } } };
        }
        const ok = r.produces
            ? { description: 'OK', content: { [r.produces]: {} } }
            : { description: 'OK', content: { 'application/json': r.example !== undefined ? { example: r.example } : {} } };
        op.responses = { 200: ok };
        for (const [code, desc] of Object.entries(r.responses || {})) {
            op.responses[code] = { description: String(desc) };
        }
        (paths[oaPath] = paths[oaPath] || {})[r.method.toLowerCase()] = op;
    }
    return { openapi: '3.0.3', info, paths };
}

/** Register GET /api and GET /api/openapi.json on app. */
function serveRouteDocs(app, info = {}) {
    const registry = installRouteDocs(app);
    const apiInfo = { title: info.title || 'API', version: info.version || '0.0.0',
        description: info.description || '' };

    app.get('/api', {
        summary: 'This list: every route the server has, with its description',
        tags: ['docs'],
        query: { undocumented: '1 to list only routes without a description',
                 tag: 'only routes with this tag', q: 'only routes whose path or summary contains this text' },
        example: { title: 'AirSquawk API', version: '3.0.0', count: 1, documented: 1, routes: [{ method: 'GET', path: '/api/health', summary: '...' }] },
    }, (req, res) => {
        let routes = registry.map(publicEntry);
        if (req.query.undocumented === '1') routes = routes.filter(r => !r.documented);
        if (req.query.tag) routes = routes.filter(r => (r.tags || []).includes(String(req.query.tag)));
        if (req.query.q) {
            const q = String(req.query.q).toLowerCase();
            routes = routes.filter(r => r.path.toLowerCase().includes(q) || (r.summary || '').toLowerCase().includes(q));
        }
        res.json({
            ...apiInfo,
            openapi: '/api/openapi.json',
            count: registry.length,
            documented: registry.filter(r => r.documented).length,
            shadowed: findShadowedRoutes(registry),
            routes,
        });
    });

    app.get('/api/openapi.json', {
        summary: 'Every /api route as an OpenAPI 3 document',
        tags: ['docs'],
    }, (req, res) => {
        res.json(toOpenApi(registry, apiInfo));
    });
}

module.exports = { installRouteDocs, describeRoute, serveRouteDocs, findShadowedRoutes, toOpenApi, pathShape };
