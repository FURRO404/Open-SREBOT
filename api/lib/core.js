// Config, logging, database handles, the response cache and the reply helpers.
const fs = require('fs');
const express = require('express');
const path = require('path');
const sqlite3 = require('sqlite3');

const STORAGE_ROOT = (process.env.STORAGE_VOL_PATH || '').trim();
if (!STORAGE_ROOT) throw new Error('STORAGE_VOL_PATH must be set');

const config = {
    STORAGE_ROOT,
    PORT: Number(process.env.SREBOT_API_PORT || 6000),
    API_BEARER_TOKEN: process.env.SREBOT_API_BEARER_TOKEN || '',
    DB_PATH: path.join(STORAGE_ROOT, 'sq_battles.db'),
    SQUADRONS_DB_PATH: path.join(STORAGE_ROOT, 'squadrons.db'),
    WL_DB_PATH: path.join(STORAGE_ROOT, 'wl.db'),
    POINTS_DB_PATH: path.join(STORAGE_ROOT, 'points.db'),
    REPLAYS_PATH: path.join(STORAGE_ROOT, 'REPLAYS'),
    COMPS_PATH: path.join(STORAGE_ROOT, 'COMPS'),
    CACHE_PATH: path.join(STORAGE_ROOT, 'CACHE'),
    USAGE_DB_PATH: path.join(STORAGE_ROOT, 'usage.db'),
};

function fmt(extra) {
    return extra && Object.keys(extra).length ? JSON.stringify(extra) : '';
}
const log = {
    info: (msg, extra) => console.log(`[${new Date().toISOString()}] [INFO] ${msg}`, fmt(extra)),
    warn: (msg, extra) => console.warn(`[${new Date().toISOString()}] [WARN] ${msg}`, fmt(extra)),
    error: (msg, err, extra) => console.error(`[${new Date().toISOString()}] [ERROR] ${msg}`,
        err ? (err.message || err) : '', fmt(extra)),
};

// ─── Databases ──────────────────────────────────────────────────────────
// Every handle is read-only. The bot owns all schema and all writes.
// sq_battles.db has `db` for short queries and `bg` for the long ones
// (boards, season meta), so a long query never blocks a page. A handle runs
// one query at a time, so `bg` has two handles: each query goes to the one
// with fewer queries in progress.

function wrap(handle, name) {
    return {
        name,
        handle,
        all(sql, params = []) {
            if (!handle) return Promise.resolve([]);
            return new Promise((resolve, reject) =>
                handle.all(sql, params, (err, rows) => (err ? reject(err) : resolve(rows || []))));
        },
        get(sql, params = []) {
            if (!handle) return Promise.resolve(null);
            return new Promise((resolve, reject) =>
                handle.get(sql, params, (err, row) => (err ? reject(err) : resolve(row || null))));
        },
    };
}

function openReadOnly(file, name, { required = false } = {}) {
    if (!fs.existsSync(file)) {
        if (required) {
            log.error('Database file is missing', null, { file });
            process.exit(1);
        }
        log.warn('Database file is missing; its data is empty', { file });
        return wrap(null, name);
    }
    const handle = new sqlite3.Database(file, sqlite3.OPEN_READONLY, (err) => {
        if (err) {
            log.error('Failed to open database', err, { file });
            if (required) process.exit(1);
        }
    });
    handle.configure('busyTimeout', 5000);
    return wrap(handle, name);
}

const db = openReadOnly(config.DB_PATH, 'sq_battles', { required: true });
function pool(handles) {
    const busy = handles.map(() => 0);
    const run = (method) => async (sql, params) => {
        const i = busy.indexOf(Math.min(...busy));
        busy[i] += 1;
        try {
            return await handles[i][method](sql, params);
        } finally {
            busy[i] -= 1;
        }
    };
    return { name: 'sq_battles_bg', all: run('all'), get: run('get') };
}
const bg = pool([1, 2].map((n) => openReadOnly(config.DB_PATH, `sq_battles_bg${n}`, { required: true })));
const squadronsDb = openReadOnly(config.SQUADRONS_DB_PATH, 'squadrons');
const wlDb = openReadOnly(config.WL_DB_PATH, 'wl');
const pointsDb = openReadOnly(config.POINTS_DB_PATH, 'points');

// ─── Response cache ─────────────────────────────────────────────────────
// One cache for every route. A fresh entry is returned as is. A stale entry
// is returned at once and refreshed in the background (stale-while-revalidate).
// Two requests for the same missing key share one computation.

const CACHE_MAX_ENTRIES = 400;
const cacheEntries = new Map();   // key -> { data, at, ttl }
const cacheInFlight = new Map();  // key -> Promise

function refresh(key, ttl, compute) {
    const running = cacheInFlight.get(key);
    if (running) return running;
    const promise = Promise.resolve()
        .then(compute)
        .then((data) => {
            cacheEntries.delete(key);
            cacheEntries.set(key, { data, at: Date.now(), ttl });
            if (cacheEntries.size > CACHE_MAX_ENTRIES) {
                cacheEntries.delete(cacheEntries.keys().next().value);
            }
            return data;
        })
        .finally(() => cacheInFlight.delete(key));
    cacheInFlight.set(key, promise);
    return promise;
}

function cached(key, ttl, compute) {
    const entry = cacheEntries.get(key);
    if (entry) {
        // Move to the end, so the oldest-used entry is the one to drop.
        cacheEntries.delete(key);
        cacheEntries.set(key, entry);
        if (Date.now() - entry.at >= entry.ttl) {
            refresh(key, ttl, compute).catch((err) =>
                log.warn('Background cache refresh failed', { key, error: err && err.message }));
        }
        return Promise.resolve(entry.data);
    }
    return refresh(key, ttl, compute);
}

function cacheStats() {
    return { entries: cacheEntries.size, in_flight: cacheInFlight.size };
}

// ── Replies ──────────────────────────────────────────────────────────────────
// GET replies are cached by the web server and browsers for maxAge seconds,
// then served stale for up to swr seconds while they refresh. Express adds
// an ETag, so a repeat request with If-None-Match gets a 304.
function send(res, body, { maxAge = 60, swr = 300 } = {}) {
    if (!res.get('Cache-Control')) {
        res.set('Cache-Control', maxAge > 0
            ? `public, max-age=${maxAge}, stale-while-revalidate=${swr}`
            : 'no-store');
    }
    res.json(body);
}

function fail(res, status, message, extra = {}) {
    res.set('Cache-Control', 'no-store');
    return res.status(status).json({ error: message, ...extra });
}

// limit/offset from the query. `def` = null means "no limit".
function paging(query, def, max) {
    const raw = parseInt(query.limit, 10);
    const limit = Number.isFinite(raw) && raw > 0 ? Math.min(raw, max) : def;
    const off = parseInt(query.offset, 10);
    return { limit, offset: Number.isFinite(off) && off > 0 ? off : 0 };
}

// A Router whose async handlers send a 500 when they throw.
function router() {
    const r = express.Router();
    for (const method of ['get', 'post']) {
        const original = r[method].bind(r);
        r[method] = (path, ...handlers) => original(path, ...handlers.map((h) => (req, res, next) => {
            Promise.resolve(h(req, res, next)).catch((err) => {
                log.error('Request failed', err, { path: req.originalUrl });
                if (!res.headersSent) fail(res, 500, 'Database error', { errorCode: 'API_ERROR' });
            });
        }));
    }
    return r;
}

module.exports = { config, log, db, bg, squadronsDb, wlDb, pointsDb, cached, cacheStats, send, fail, paging, router };
