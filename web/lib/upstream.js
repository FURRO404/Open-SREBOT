// Reads from the stats API (api/) and from squadrons.db.
//
// The stats API caches its own replies and sends Cache-Control and ETag.
// apiProxy passes those through, so a browser revalidates with If-None-Match
// and gets a 304 with no body.
const fs = require('fs');
const fetch = require('node-fetch');
const sqlite3 = require('sqlite3');
const { config, log } = require('./config');

const PASSED_HEADERS = ['content-type', 'cache-control', 'etag', 'last-modified'];

function apiQuery(query, allowed) {
    const qs = new URLSearchParams();
    for (const [key, value] of Object.entries(query || {})) {
        if (allowed && !allowed.includes(key)) continue;
        if (value === undefined || value === null || value === '') continue;
        qs.append(key, String(value));
    }
    const text = qs.toString();
    return text ? `?${text}` : '';
}

function apiHeaders(extra = {}) {
    const headers = { ...extra };
    if (config.API_BEARER_TOKEN) headers.authorization = `Bearer ${config.API_BEARER_TOKEN}`;
    return headers;
}

// Sends the upstream reply as it is. `fallback` is merged into the JSON error
// body when the API cannot be reached, so a page gets the empty lists it expects.
async function apiProxy(req, res, upstreamPath, { allowed = null, query = req.query, fallback = {}, timeoutMs = 30000 } = {}) {
    const url = `${config.API_BASE}${upstreamPath}${apiQuery(query, allowed)}`;
    const extra = req.headers['if-none-match'] ? { 'if-none-match': req.headers['if-none-match'] } : {};
    try {
        const upstream = await fetch(url, { headers: apiHeaders(extra), signal: AbortSignal.timeout(timeoutMs) });
        for (const name of PASSED_HEADERS) {
            const value = upstream.headers.get(name);
            if (value) res.set(name, value);
        }
        if (upstream.status === 304) return res.status(304).end();
        res.status(upstream.status).send(Buffer.from(await upstream.arrayBuffer()));
    } catch (error) {
        const timedOut = error && (error.name === 'TimeoutError' || error.name === 'AbortError');
        log.error(`[API proxy] ${upstreamPath} failed`, error);
        res.status(timedOut ? 504 : 503).json({
            ...fallback,
            error: timedOut ? 'Stats API request timed out' : 'Stats API unavailable',
        });
    }
}

// Reads JSON from the stats API for a server-rendered page. Throws with
// `statusCode` set when the API answers with an error.
async function apiJson(upstreamPath, query, { allowed = null, timeoutMs = 30000 } = {}) {
    const response = await fetch(`${config.API_BASE}${upstreamPath}${apiQuery(query, allowed)}`,
        { headers: apiHeaders(), signal: AbortSignal.timeout(timeoutMs) });
    if (!response.ok) {
        const err = new Error(`API returned status ${response.status}`);
        err.statusCode = response.status;
        throw err;
    }
    return response.json();
}

const isNumericUid = (uid) => typeof uid === 'string' && /^\d+$/.test(uid);

// ── squadrons.db (read-only) ────────────────────────────────────────────────

let squadronsDb = null;

function openSquadronsDb() {
    squadronsDb = fs.existsSync(config.SQUADRONS_DB_PATH)
        ? new sqlite3.Database(config.SQUADRONS_DB_PATH, sqlite3.OPEN_READONLY)
        : null;
}

// The latest roster row for a player, or null.
function getRosterMemberByUid(uid) {
    return new Promise((resolve) => {
        if (!squadronsDb || !uid) return resolve(null);
        squadronsDb.get(
            `SELECT sm.uid, sm.nick, sm.clan_id, sm.points, sd.tag_name, sd.short_name, sd.long_name
             FROM squadron_members sm
             LEFT JOIN squadrons_data sd ON sm.clan_id = sd.clan_id
             WHERE sm.uid = ?
             ORDER BY sm.updated_at DESC
             LIMIT 1`,
            [uid],
            (err, row) => {
                if (err) {
                    log.error('Failed to load roster member by UID', err, { uid });
                    return resolve(null);
                }
                resolve(row || null);
            }
        );
    });
}

// A player's nick: from the roster, else the stats API, else the uid.
async function resolveKnownPlayer(uid) {
    const safeUid = String(uid || '').trim();
    const unknown = { uid: safeUid, nick: safeUid, avatarUrl: null, known: false };
    if (!isNumericUid(safeUid)) return unknown;

    const rosterMember = await getRosterMemberByUid(safeUid).catch(() => null);
    if (rosterMember) return { uid: safeUid, nick: rosterMember.nick || safeUid, avatarUrl: null, known: true };

    try {
        const player = await apiJson(`/api/player/${encodeURIComponent(safeUid)}`, {}, { timeoutMs: 10000 });
        return {
            uid: safeUid,
            nick: player.nick || player.nickname || safeUid,
            avatarUrl: player.avatar_url || player.avatarUrl || null,
            known: true,
        };
    } catch (err) {
        if (err.statusCode !== 404) log.warn('[AUTH] Failed to resolve player:', err.message, { uid: safeUid });
    }
    return unknown;
}

module.exports = {
    apiProxy,
    apiJson,
    isNumericUid,
    openSquadronsDb,
    getRosterMemberByUid,
    resolveKnownPlayer,
};
