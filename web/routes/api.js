// /api/* JSON routes for the site's own scripts. Most pass a checked request
// through to the stats API (api/); none has data of its own besides
// /api/stats and /api/seasons.
const express = require('express');
const seasons = require('../../api/shared/seasons');
const { config, log } = require('../lib/config');
const { apiCors } = require('../lib/security');
const { apiProxy, apiJson, isNumericUid } = require('../lib/upstream');
const { countSearch } = require('../lib/usage');
const { guildCount } = require('./pages');

const router = express.Router();

// GET routes with the strict API CORS policy.
function get(path, handler) {
    router.get(path, apiCors, handler);
}

const badUid = (res, uid) => res.status(400).json({ error: 'Invalid UID format', message: 'UID must be numeric', uid });
const isSessionId = (id) => /^[0-9a-fA-F]+$/.test(id || '');

// ── Players ─────────────────────────────────────────────────────────────────

get('/api/player/:uid', (req, res) => {
    if (!/^\d+$/.test(req.params.uid || '')) return badUid(res, req.params.uid);
    apiProxy(req, res, `/api/player/${req.params.uid}`, { allowed: ['start_date', 'end_date'] });
});

get('/api/player/:uid/games', (req, res) => {
    if (!/^\d+$/.test(req.params.uid || '')) return badUid(res, req.params.uid);
    apiProxy(req, res, `/api/player/${req.params.uid}/games`, {
        allowed: ['start_date', 'end_date', 'limit', 'offset'],
        fallback: { uid: req.params.uid, nick: '', games: [], total_games_returned: 0 },
    });
});

get('/api/player/:uid/history', (req, res) => {
    if (!/^\d+$/.test(req.params.uid || '')) return badUid(res, req.params.uid);
    apiProxy(req, res, `/api/player/${req.params.uid}/history`);
});

get('/api/search/:nickname', (req, res) => {
    const nickname = req.params.nickname || '';
    const empty = { search_term: nickname, results: [], total_found: 0, limited_to: 50 };
    if (nickname.trim().length < 2) {
        return res.status(400).json({ ...empty, error: 'Nickname must be at least 2 characters long' });
    }
    countSearch(req, res, [['player', nickname]]);
    apiProxy(req, res, `/api/search/${encodeURIComponent(nickname)}`, { query: {}, fallback: empty });
});

// Light search for the search boxes: up to 25 hits (100 with clan_id).
get('/api/players/search', (req, res) => {
    if (!req.query.uids) countSearch(req, res, [['player', req.query.q]]);
    apiProxy(req, res, '/api/players/search', { allowed: ['q', 'limit', 'clan_id', 'uids'], fallback: { results: [] } });
});

// The signed-in player's dashboard, and only theirs: the uid comes from the
// session, never from the request.
router.get('/api/dashboard', async (req, res) => {
    res.set('Cache-Control', 'private, no-store');
    if (!req.authUser || !isNumericUid(String(req.authUser.uid))) {
        return res.status(401).json({ error: 'Sign in required' });
    }
    const uid = String(req.authUser.uid);
    try {
        res.json(await apiJson(`/api/player/${uid}/dashboard`, {}, { timeoutMs: 20000 }));
    } catch (err) {
        if (err.statusCode === 404) return res.status(404).json({ error: 'No games tracked', empty: true });
        log.error('[Dashboard] Failed to load', err, { uid });
        res.status(503).json({ error: 'Dashboard unavailable' });
    }
});

// ── Matches ─────────────────────────────────────────────────────────────────

get('/api/match/:sessionId', (req, res) => {
    if (!isSessionId(req.params.sessionId)) return res.status(400).json({ error: 'Invalid session ID format' });
    apiProxy(req, res, `/api/match/${req.params.sessionId}`, { query: {} });
});

get('/api/match/:sessionId/replay', (req, res) => {
    if (!isSessionId(req.params.sessionId)) return res.status(400).json({ error: 'Invalid session ID format' });
    apiProxy(req, res, `/api/match/${req.params.sessionId}/replay`, { query: {} });
});

get('/api/games/search', (req, res) => {
    const { player, squadron, map } = req.query;
    countSearch(req, res, [['game-player', player], ['game-squadron', squadron], ['game-map', map]]);
    apiProxy(req, res, '/api/games/search', {
        allowed: ['player', 'map', 'squadron', 'time_from', 'time_to', 'limit', 'players'],
        fallback: { total_matches: 0, matches: [] },
    });
});

get('/api/maps', (req, res) => apiProxy(req, res, '/api/maps', { query: {} }));

// ── Analytics ───────────────────────────────────────────────────────────────

const SQUADRON_VIEWS = new Set(['maps', 'time', 'comps', 'consistency', 'matchup']);
const VEHICLE_VIEWS = new Set(['stats', 'players', 'squadrons', 'maps']);
const PLAYER_VIEWS = new Set(['maps', 'squadmates', 'time', 'timeline', 'matchup']);
const unknownView = (res) => res.status(400).json({ error: 'Unknown analytics view' });

get('/api/analytics/vehicle-list', (req, res) => apiProxy(req, res, '/api/analytics/vehicle-list', { query: {} }));

get('/api/analytics/meta', (req, res) => apiProxy(req, res, '/api/analytics/meta', { allowed: ['season', 'br'] }));

get('/api/analytics/vehicle/:view/:vehicle', (req, res) => {
    const { view, vehicle } = req.params;
    if (!VEHICLE_VIEWS.has(view)) return unknownView(res);
    apiProxy(req, res, `/api/analytics/vehicle/${view}/${encodeURIComponent(vehicle)}`);
});

get('/api/analytics/player/:view/:uid', (req, res) => {
    const { view, uid } = req.params;
    if (!PLAYER_VIEWS.has(view)) return unknownView(res);
    apiProxy(req, res, `/api/analytics/player/${view}/${encodeURIComponent(uid)}`);
});

get('/api/analytics/:view/:squadron', (req, res) => {
    const { view, squadron } = req.params;
    if (!SQUADRON_VIEWS.has(view)) return unknownView(res);
    apiProxy(req, res, `/api/analytics/${view}/${encodeURIComponent(squadron)}`);
});

// lang= gives one language, a much smaller reply.
get('/api/i18n/vehicles', (req, res) => apiProxy(req, res, '/api/i18n/vehicles', { allowed: ['lang'] }));

// ── Squadrons ───────────────────────────────────────────────────────────────

const SQUADRON_QUERY = ['start_date', 'end_date', 'season', 'week'];

// vehicles=0 leaves out the per-vehicle list.
get('/api/squadrons/:name', (req, res) => {
    apiProxy(req, res, `/api/squadrons/${encodeURIComponent(req.params.name)}`, {
        allowed: [...SQUADRON_QUERY, 'vehicles'],
        fallback: { players: [] },
    });
});

get('/api/squadrons/:name/history', (req, res) => {
    apiProxy(req, res, `/api/squadrons/${encodeURIComponent(req.params.name)}/history`, { query: {} });
});

get('/api/squadrons/:name/games', (req, res) => {
    apiProxy(req, res, `/api/squadrons/${encodeURIComponent(req.params.name)}/games`, {
        allowed: [...SQUADRON_QUERY, 'limit', 'offset'],
        fallback: { games: [], total_games_returned: 0 },
    });
});

// ── Leaderboards ────────────────────────────────────────────────────────────
// The stats API keeps each full list in memory and pages it.

get('/api/leaderboard/players', (req, res) => {
    apiProxy(req, res, '/api/leaderboard/players', {
        allowed: ['start_date', 'end_date', 'limit', 'offset', 'sort', 'order', 'q', 'squadron', 'min_battles'],
        fallback: { players: [], total_players: 0 },
    });
});

// The vehicles page sends page/limit and reads `pagination`. group=vehicle
// (one row for each vehicle) goes through as it is.
get('/api/leaderboard/vehicles', async (req, res) => {
    if (req.query.group === 'vehicle') {
        return apiProxy(req, res, '/api/leaderboard/vehicles', {
            allowed: ['group', 'vehicle_internal', 'start_date', 'end_date'],
            fallback: { vehicles: [] },
        });
    }
    const pageNum = Math.max(1, parseInt(req.query.page, 10) || 1);
    const limitNum = Math.min(100, Math.max(1, parseInt(req.query.limit, 10) || 25));
    const empty = { vehicles: [], pagination: { page: 1, limit: limitNum, total_rows: 0, total_pages: 0 }, squadrons: [] };
    try {
        const query = { ...req.query, limit: limitNum, offset: (pageNum - 1) * limitNum, include_squadrons: 1 };
        delete query.page;
        const data = await apiJson('/api/leaderboard/vehicles', query, { allowed: [
            'start_date', 'end_date', 'limit', 'offset', 'sort', 'order', 'search', 'squadron',
            'min_kills', 'vehicle_internal', 'include_squadrons',
        ] });
        const totalRows = data.total_rows || 0;
        res.set('Cache-Control', 'public, max-age=60, stale-while-revalidate=300');
        res.json({
            vehicles: data.vehicles || [],
            pagination: { page: pageNum, limit: limitNum, total_rows: totalRows, total_pages: Math.ceil(totalRows / limitNum) || 1 },
            squadrons: data.squadrons || [],
            truncated: false,
            date_filter: data.date_filter || null,
        });
    } catch (error) {
        log.error('Error in vehicle leaderboard proxy:', error);
        res.status(error.statusCode || 503).json({ ...empty, error: 'Failed to fetch vehicle leaderboard data' });
    }
});

get('/api/leaderboard/stats', (req, res) => {
    apiProxy(req, res, '/api/leaderboard/stats', {
        allowed: ['start_date', 'end_date'],
        fallback: { total_players: 0, total_vehicles_used: 0, total_battles: 0, total_matches: 0, top_vehicles: [] },
    });
});

get('/api/leaderboard/squadrons', (req, res) => {
    apiProxy(req, res, '/api/leaderboard/squadrons', {
        allowed: ['start_date', 'end_date', 'limit', 'offset', 'sort', 'order', 'q'],
        fallback: { squadrons: [], total_squadrons: 0 },
    });
});

// ── Site stats, seasons, support link ───────────────────────────────────────

// Home page counters: servers from the bot's guild report, players and
// battles from the stats API. Cached for 5 minutes.
const STATS_CACHE_TTL = 5 * 60 * 1000;
const COMMAND_COUNT = 41;
let statsCache = null;
let statsCacheTime = 0;

get('/api/stats', async (req, res) => {
    const now = Date.now();
    if (!statsCache || now - statsCacheTime >= STATS_CACHE_TTL) {
        let users = 0;
        let battles = 0;
        try {
            const data = await apiJson('/api/leaderboard/stats', {});
            users = data.total_players || 0;
            battles = data.total_matches || 0;
        } catch { /* the API may be down */ }
        statsCache = { servers: guildCount(), users, battles, commands: COMMAND_COUNT };
        statsCacheTime = now;
    }
    res.json({ ...statsCache, uptime: Math.floor(process.uptime()) });
});

router.get('/api/seasons', (req, res) => {
    try {
        res.json(seasons.getSeasonDetails());
    } catch (err) {
        log.error('/api/seasons error:', err);
        res.status(500).json({ error: 'seasons parse failed' });
    }
});

get('/api/support', (req, res) => res.json({ supportUrl: config.SUPPORT_URL }));

module.exports = { router };
