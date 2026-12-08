// Date filters and the stats source that reads the day summary table
// (pgh_day) for full days and player_games_hist for the rest.
const { db, log, cached } = require('./core');

const DAY = 86400;

// ─── Date filters ───────────────────────────────────────────────────────

function parseDateValue(raw, isEnd) {
    if (raw == null || raw === '') return null;
    const value = String(raw).trim();
    if (!value) return null;
    // Epoch: 13 digits or more = milliseconds, else seconds.
    if (/^\d+$/.test(value)) {
        const n = Number(value);
        if (!Number.isFinite(n)) return null;
        return value.length >= 13 ? Math.floor(n / 1000) : n;
    }
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return null;
    // A date-only end includes the full UTC day.
    if (isEnd && /^\d{4}-\d{2}-\d{2}$/.test(value)) date.setUTCHours(23, 59, 59, 999);
    return Math.floor(date.getTime() / 1000);
}

// season and week are accepted and echoed, but the caller must send the
// concrete start_date/end_date (the old API did the same).
function parseDateFilters(query) {
    const { start_date, end_date, season, week } = query || {};
    const start = parseDateValue(start_date, false);
    const end = parseDateValue(end_date, true);
    let description = null;
    if (start && end) description = `${start_date} to ${end_date}`;
    else if (start) description = `from ${start_date}`;
    else if (end) description = `up to ${end_date}`;
    return {
        start,
        end,
        hasFilter: start !== null || end !== null,
        meta() {
            if (start === null && end === null) return { applied: false, description: 'All-time stats' };
            return {
                applied: true,
                start_date: start ? new Date(start * 1000).toISOString() : null,
                end_date: end ? new Date(end * 1000).toISOString() : null,
                season: season || null,
                week: week ? parseInt(week, 10) : null,
                description: description || 'Custom date range',
            };
        },
        key: `${start ?? ''}_${end ?? ''}`,
    };
}

// Plain range clause for player_games_hist or match_summary.
function timeClause(filters, column = 'endtime_unix') {
    const parts = [];
    const params = [];
    if (filters.start != null) { parts.push(`${column} >= ?`); params.push(filters.start); }
    if (filters.end != null) { parts.push(`${column} <= ?`); params.push(filters.end); }
    return { clause: parts.length ? ` AND ${parts.join(' AND ')}` : '', params };
}

// Cache lifetime: a range that ended over a day ago does not change.
function ttlFor(filters, liveMs = 2 * 60 * 1000) {
    const now = Math.floor(Date.now() / 1000);
    if (filters.end != null && filters.end < now - DAY) return 24 * 60 * 60 * 1000;
    return liveMs;
}

// ─── Summary table state ────────────────────────────────────────────────
// The bot rebuilds a day of pgh_day after it writes that day's games, and
// moves rollup_state.pgh_day_built_to forward. Days after it come from the
// raw table. If the summary tables are missing, everything comes from raw.

let builtTo = -1;
let hasHeavy = false;

async function refreshRollupState() {
    try {
        const row = await db.get(`SELECT value FROM rollup_state WHERE key = 'pgh_day_built_to'`);
        builtTo = row && row.value != null ? Number(row.value) : -1;
        const cols = await db.all('PRAGMA table_info(pgh_day)');
        hasHeavy = cols.some((c) => c.name === 'heavy');
    } catch (err) {
        if (builtTo !== -1) log.warn('Summary table state unavailable; using raw rows', { error: err.message });
        builtTo = -1;
    }
}

function rollupState() {
    return { built_to_day: builtTo, has_heavy: hasHeavy };
}

// ─── Stats source ───────────────────────────────────────────────────────
// statsSource(filters, where) returns SQL for a derived table with the
// columns below, one row per (day, player, squadron, vehicle) or per raw
// game. Group and sum it as needed. `where` is a list of conditions that use
// only these column names: uid, clan_id, squadron_name, vehicle_internal, vehicle.
//
//   day, uid, clan_id (0 = unknown), squadron_name, vehicle_internal ('' = none),
//   vehicle, battles, wins, ground_kills, air_kills, assists, captures, deaths, heavy

const RAW_COLUMNS = `
    endtime_unix / ${DAY} AS day, UID AS uid, COALESCE(clan_id, 0) AS clan_id, squadron_name,
    COALESCE(vehicle_internal, '') AS vehicle_internal, vehicle, 1 AS battles,
    CASE WHEN UPPER(victor_bool) = 'WIN' THEN 1 ELSE 0 END AS wins,
    ground_kills, air_kills, assists, captures, deaths, 0 AS heavy`;

const ROLLUP_COLUMNS = `
    day, uid, clan_id, squadron_name, vehicle_internal, vehicle, battles, wins,
    ground_kills, air_kills, assists, captures, deaths`;

// Raw rows name the player column UID.
const rawCondition = (cond) => cond.replace(/\buid\b/g, 'UID');

// rollupIndex names an index for the pgh_day part (INDEXED BY).
function statsSource(filters, where = [], { rollupIndex = null } = {}) {
    const conds = where.map((w) => w.sql);
    const condParams = where.flatMap((w) => w.params || []);
    const lo = filters.start != null ? filters.start : 0;
    const hi = filters.end;                         // inclusive, null = open
    const firstDay = Math.ceil(lo / DAY);
    let lastDay = hi == null ? builtTo : Math.floor((hi + 1) / DAY) - 1;
    lastDay = Math.min(lastDay, builtTo);

    const parts = [];
    const params = [];
    const rawPart = (from, to) => {
        const time = [];
        const timeParams = [];
        if (from != null) { time.push('endtime_unix >= ?'); timeParams.push(from); }
        if (to != null) { time.push('endtime_unix < ?'); timeParams.push(to); }
        const all = [...time, ...conds.map(rawCondition)];
        parts.push(`SELECT ${RAW_COLUMNS} FROM player_games_hist${all.length ? ` WHERE ${all.join(' AND ')}` : ''}`);
        params.push(...timeParams, ...condParams);
    };

    if (firstDay <= lastDay) {
        if (lo < firstDay * DAY) rawPart(lo, firstDay * DAY);
        const heavy = hasHeavy ? 'heavy' : '0 AS heavy';
        const all = ['day >= ?', 'day <= ?', ...conds];
        const hint = rollupIndex ? ` INDEXED BY ${rollupIndex}` : '';
        parts.push(`SELECT ${ROLLUP_COLUMNS}, ${heavy} FROM pgh_day${hint} WHERE ${all.join(' AND ')}`);
        params.push(firstDay, lastDay, ...condParams);
        const tailStart = (lastDay + 1) * DAY;
        if (hi == null || tailStart <= hi) rawPart(tailStart, hi == null ? null : hi + 1);
    } else {
        rawPart(filters.start, hi == null ? null : hi + 1);
    }
    return { sql: `(${parts.join(' UNION ALL ')})`, params };
}

const SUMS = `
    SUM(battles) AS battles, SUM(wins) AS wins,
    SUM(ground_kills) AS ground_kills, SUM(air_kills) AS air_kills,
    SUM(ground_kills + air_kills) AS kills, SUM(assists) AS assists,
    SUM(captures) AS captures, SUM(deaths) AS deaths, SUM(heavy) AS heavy`;

// ─── Small helpers ──────────────────────────────────────────────────────

const round1 = (v) => parseFloat(Number(v).toFixed(1));
const kdr1 = (kills, deaths) => round1(deaths > 0 ? kills / deaths : kills);
const winRate1 = (wins, games) => round1(games > 0 ? (wins / games) * 100 : 0);
const pct10 = (w, n) => (n > 0 ? Math.round((w / n) * 1000) / 10 : 0);
const placeholders = (list) => list.map(() => '?').join(',');

// ── Performance rating ───────────────────────────────────────────────────────
// Performance rating (0-5): a weighted percentile of a player's or a
// squadron's stats against every player or squadron in the same date range.

const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

function normalize(row) {
    const n = (v) => Math.max(0, Number(v) || 0);
    const games = n(row && row.games);
    const kills = n(row && row.kills);
    const deaths = n(row && row.deaths);
    const wins = n(row && row.wins);
    return {
        kdr: deaths > 0 ? kills / deaths : kills,
        kills_per_game: games > 0 ? kills / games : 0,
        heavy_rate: games > 0 ? n(row.heavy) / games : 0,
        win_rate: games > 0 ? (wins / games) * 100 : 0,
        assists_per_game: games > 0 ? n(row.assists) / games : 0,
        captures_per_game: games > 0 ? n(row.captures) / games : 0,
        deaths_per_game: games > 0 ? deaths / games : 0,
        games_log: Math.log1p(games),
        games,
    };
}

const METRICS = ['kdr', 'kills_per_game', 'heavy_rate', 'win_rate', 'assists_per_game',
    'captures_per_game', 'deaths_per_game', 'games_log'];

function buildBenchmark(rows) {
    const norm = rows.map(normalize);
    const metrics = {};
    for (const m of METRICS) metrics[m] = norm.map((r) => r[m]).sort((a, b) => a - b);
    return { metrics };
}

function bound(values, value, strict) {
    let lo = 0;
    let hi = values.length;
    while (lo < hi) {
        const mid = (lo + hi) >> 1;
        if (strict ? values[mid] < value : values[mid] <= value) lo = mid + 1;
        else hi = mid;
    }
    return lo;
}

function percentile(value, values, lowerIsBetter = false) {
    if (!values || !values.length) return 0;
    if (lowerIsBetter) return (values.length - bound(values, value, true)) / values.length;
    return bound(values, value, false) / values.length;
}

function score(row, benchmark) {
    const s = normalize(row || {});
    const m = (benchmark && benchmark.metrics) || {};
    const weighted =
        0.32 * percentile(s.kdr, m.kdr) +
        0.23 * percentile(s.heavy_rate, m.heavy_rate) +
        0.14 * percentile(s.kills_per_game, m.kills_per_game) +
        0.10 * percentile(s.games_log, m.games_log) +
        0.06 * percentile(s.win_rate, m.win_rate) +
        0.06 * percentile(s.assists_per_game, m.assists_per_game) +
        0.04 * percentile(s.captures_per_game, m.captures_per_game) +
        0.05 * percentile(s.deaths_per_game, m.deaths_per_game, true);
    const sample = clamp(Math.sqrt(s.games / 10), 0, 1);
    return Number(clamp(5 * weighted * sample, 0, 5).toFixed(2));
}

const PLAYER_SUMS = `SUM(battles) AS games, SUM(wins) AS wins, SUM(ground_kills + air_kills) AS kills,
    SUM(assists) AS assists, SUM(captures) AS captures, SUM(deaths) AS deaths, SUM(heavy) AS heavy`;

async function performancePlayerStats(conn, filters, uids) {
    const where = uids ? [{ sql: `uid IN (${placeholders(uids)})`, params: uids }] : [];
    // All players for all time: the covering index gives the rows in uid order.
    const allTime = !uids && filters.start == null;
    const src = statsSource(filters, where, allTime ? { rollupIndex: 'idx_pghd_uv' } : {});
    const rows = await conn.all(`SELECT uid, ${PLAYER_SUMS} FROM ${src.sql} GROUP BY uid`, src.params);
    return new Map(rows.map((r) => [String(r.uid), r]));
}

// Squadron games and wins count matches, not player-games. Kills and the
// other sums are over all members in those matches.
async function performanceSquadronStats(conn, filters, clanIds) {
    const clanWhere = clanIds ? [{ sql: `clan_id IN (${placeholders(clanIds)})`, params: clanIds }] : [{ sql: 'clan_id <> 0' }];
    const src = statsSource(filters, clanWhere);
    const sums = await conn.all(
        `SELECT clan_id, SUM(ground_kills + air_kills) AS kills, SUM(assists) AS assists,
                SUM(captures) AS captures, SUM(deaths) AS deaths, SUM(heavy) AS heavy
         FROM ${src.sql} GROUP BY clan_id`, src.params);
    const t = timeClause(filters);
    const idFilter = (col) => (clanIds ? ` AND ${col} IN (${placeholders(clanIds)})` : ` AND ${col} IS NOT NULL`);
    const games = await conn.all(
        `SELECT clan_id, COUNT(*) AS games, SUM(win) AS wins FROM (
             SELECT winning_clan_id AS clan_id, 1 AS win FROM match_summary WHERE 1=1${t.clause}${idFilter('winning_clan_id')}
             UNION ALL
             SELECT losing_clan_id AS clan_id, 0 AS win FROM match_summary WHERE 1=1${t.clause}${idFilter('losing_clan_id')}
         ) GROUP BY clan_id`,
        [...t.params, ...(clanIds || []), ...t.params, ...(clanIds || [])]);
    const out = new Map();
    for (const r of sums) out.set(Number(r.clan_id), { ...r, games: 0, wins: 0 });
    for (const g of games) {
        const e = out.get(Number(g.clan_id)) || { kills: 0, assists: 0, captures: 0, deaths: 0, heavy: 0 };
        out.set(Number(g.clan_id), { ...e, games: g.games, wins: g.wins });
    }
    return out;
}

// Benchmarks for a range, cached. They read every player in the range,
// but the covering indexes keep that short (about 1.5 s for all time), so
// they run on `db`: the board builds on `bg` take longer, and a player page
// must not wait behind them.
function benchmarks(filters) {
    return cached(`benchmarks_${filters.key}`, Math.max(ttlFor(filters), 30 * 60 * 1000), async () => {
        const [players, squads] = await Promise.all([performancePlayerStats(db, filters, null), performanceSquadronStats(db, filters, null)]);
        return {
            players: buildBenchmark([...players.values()].filter((r) => r.games >= 10)),
            squadrons: buildBenchmark([...squads.values()].filter((r) => r.games >= 10)),
        };
    });
}

const performance = {
    score,
    benchmarks,
    playerStats: (f, uids) => performancePlayerStats(db, f, uids),
    squadronStats: (f, ids) => performanceSquadronStats(db, f, ids),
};

module.exports = {
    DAY, parseDateFilters, timeClause, ttlFor, refreshRollupState, rollupState,
    statsSource, SUMS, round1, kdr1, winRate1, pct10, placeholders, performance,
};
