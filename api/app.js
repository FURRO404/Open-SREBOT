// Builds the Express app. Read-only over the bot's databases; the bot owns
// all writes. Routes are in api/routes, shared code in api/lib, and the code
// the website uses too (seasons, usage counters) in api/shared.
const crypto = require('crypto');
const express = require('express');
const cors = require('cors');
const { config, log, cacheStats, send } = require('./lib/core');
const { performance, rollupState } = require('./lib/stats');
const { translations, vehicleMeta } = require('./lib/vehicles');
const seasonsUtil = require('./shared/seasons');
const { UsageCounter, countRoutes } = require('./shared/usage');
const analytics = require('./routes/analytics');
const leaderboards = require('./routes/leaderboards');

const usage = new UsageCounter(config.USAGE_DB_PATH, 'route', { log });

const startedAt = Date.now();
const app = express();
app.disable('x-powered-by');
app.use(cors());
app.use(express.json({ limit: '64kb' }));

// One log line per request: slow ones and errors only.
app.use((req, res, next) => {
    const start = Date.now();
    res.on('finish', () => {
        const ms = Date.now() - start;
        if (ms >= 1000 || res.statusCode >= 500) {
            log.info(`${req.method} ${req.originalUrl} ${res.statusCode}`, { ms });
        }
    });
    next();
});

// Count route use by pattern. Only requests that reach a route are counted.
app.use(countRoutes(usage));

// Hashing both sides first gives timingSafeEqual equal lengths.
const tokenDigest = (value) => crypto.createHash('sha256').update(String(value)).digest();
const expectedAuth = config.API_BEARER_TOKEN ? tokenDigest(`Bearer ${config.API_BEARER_TOKEN}`) : null;

app.use('/api', (req, res, next) => {
    if (!expectedAuth) return next();
    if (crypto.timingSafeEqual(tokenDigest(req.get('authorization') || ''), expectedAuth)) return next();
    return res.status(401).json({ error: 'Unauthorized' });
});

// ── /health, /api/info and the vehicle name tables ───────────────────────────
const API_INFO = {
    name: 'SREBOT Player API',
    version: '3.0.0',
    endpoints: {
        'GET /api/player/:uid': 'Player totals and per-vehicle stats',
        'GET /api/player/:uid/games': 'Game rows for a player. limit (default 2000) and offset',
        'GET /api/player/:uid/history': 'Day-by-day player history',
        'GET /api/player/:uid/dashboard': 'Dashboard for one player: last session, stacks, daily series, vehicles, maps, squadron',
        'GET /api/search/:nickname': 'Players by nickname, with name history and all-time totals',
        'GET /api/players/search?q=': 'Light player search for search boxes (limit <= 25). clan_id= limits to one squadron. uids=1,2 gives those players',
        'GET /api/live': 'Recent match summaries',
        'GET /api/match/:sessionId': 'One match summary',
        'GET /api/match/:sessionId/replay': 'Replay logs and teams for a match',
        'GET /api/match/:sessionId/scoreboard': 'Scoreboard context for a match (replay without entity tracks)',
        'GET /api/games/search': 'Matches by player, map, squadron or time. players=0 leaves out player lists',
        'GET /api/maps': 'Map names',
        'GET /api/seasons': 'Season schedule',
        'GET /api/squadrons/resolve': 'Squadron short/tag/long (current) or name= (includes renamed squadrons)',
        'GET /api/squadrons/:squadronname': 'Squadron roster stats and summary. vehicles=0 leaves out the vehicle list',
        'GET /api/squadrons/:squadronname/history': 'Squadron battle and rating history',
        'GET /api/squadrons/:squadronname/games': 'Squadron match list. limit (default 2000) and offset',
        'GET /api/squadrons/:squadronname/comps': 'Recent comp snapshots for a squadron',
        'GET /api/leaderboard/players': 'Player leaderboard. limit, offset, sort, order, q (nick or uid), squadron, min_battles, include_squadrons. Paged rows have rank',
        'GET /api/leaderboard/squadrons': 'Squadron leaderboard. limit, offset, sort, order, q. total_battles and wins are matches',
        'GET /api/leaderboard/vehicles': 'Player-vehicle leaderboard. limit, offset, sort, order, vehicle, vehicle_internal, search, squadron, min_kills, include_squadrons. group=vehicle gives one row for each vehicle',
        'GET /api/leaderboard/stats': 'Totals and top vehicles. total_battles is player-games, total_matches is matches',
        'GET /api/analytics/*': 'Squadron, player, vehicle and season meta analytics',
        'GET /api/i18n/vehicles': 'Vehicle names. lang= gives one language',
        'GET /api/i18n/vehicle-types': 'Vehicle type letters',
        'GET /health': 'Health check',
        'GET /api/info': 'API information',
    },
    filtering: {
        core_query_params: {
            start_date: 'ISO date string or Unix timestamp, inclusive lower bound',
            end_date: 'ISO date string or Unix timestamp, inclusive upper bound',
        },
        season_filtering: 'Use GET /api/seasons to map season/week windows to timestamps before querying the data endpoints.',
        response_metadata: 'Filtered responses include a date_filter object describing the applied range',
        paging: 'Lists without limit return every row. With limit, the reply has limit, offset, returned and truncated.',
    },
};

app.get('/api/info', (req, res) => send(res, API_INFO, { maxAge: 3600 }));

app.get('/health', (req, res) => {
    res.set('Cache-Control', 'no-store');
    res.json({
        status: 'OK',
        timestamp: new Date().toISOString(),
        database: 'Connected',
        ready: true,
        uptime_ms: Date.now() - startedAt,
        rollups: rollupState(),
        cache: cacheStats(),
    });
});

app.get('/api/i18n/vehicles', (req, res) => {
    const lang = /^[a-z]{2}(-[A-Za-z]{2,4})?$/.test(String(req.query.lang || '')) ? String(req.query.lang) : null;
    send(res, translations(lang), { maxAge: 3600, swr: 86400 });
});

app.get('/api/i18n/vehicle-types', (req, res) => {
    const types = {};
    for (const [id, meta] of vehicleMeta().entries()) types[id] = (meta && meta.type) || '?';
    send(res, { source: 'vehicle_meta_cache', types }, { maxAge: 3600, swr: 86400 });
});

app.use('/api', require('./routes/players'));
app.use('/api', require('./routes/dashboard'));
app.use('/api', leaderboards.router);
app.use('/api', require('./routes/squadrons'));
app.use('/api', require('./routes/matches'));
app.use('/api', analytics.router);

app.use((err, req, res, next) => {
    log.error('Unhandled error', err, { path: req.originalUrl });
    if (!res.headersSent) res.status(500).json({ error: 'Internal server error' });
});
app.use((req, res) => res.status(404).json({ error: 'Endpoint not found', see: '/api/info' }));

// Fill the slow caches in the background: benchmarks for all time (every
// player page needs them), the all-time leaderboards, the current season
// meta, and the disk files for the ended seasons.
async function warm() {
    try {
        const seasons = seasonsUtil.getSeasonDetails();
        const current = Object.entries(seasons).filter(([, s]) => s.status === 'in_progress');
        await performance.benchmarks({ start: null, end: null, key: '_' });
        await leaderboards.warm();
        for (const [name, s] of current) await analytics.seasonMeta(name, s);
        await analytics.warmStoredMeta();
    } catch (err) {
        log.warn('Cache warm failed', { error: err.message });
    }
}

module.exports = { app, warm, usage };
