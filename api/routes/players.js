const { db, cached } = require('../lib/core');
const { parseDateFilters, timeClause, ttlFor, statsSource, SUMS, winRate1, kdr1, placeholders } = require('../lib/stats');
const players = require('../lib/players');
const { performance } = require('../lib/stats');
const { normalizeVehicleName } = require('../lib/vehicles');
const { send, fail, paging, router: makeRouter } = require('../lib/core');

const router = makeRouter();

// All-time totals for many players (search results).
async function totalsFor(uids) {
    if (!uids.length) return new Map();
    const src = statsSource({ start: null, end: null }, [{ sql: `uid IN (${placeholders(uids)})`, params: uids }]);
    const rows = await db.all(`SELECT uid, ${SUMS} FROM ${src.sql} GROUP BY uid`, src.params);
    return new Map(rows.map((r) => [String(r.uid), r]));
}

async function identities(uids) {
    const [lastRows, history] = await Promise.all([
        Promise.all(uids.map((u) => players.lastGame(u))),
        players.squadronHistory(uids),
    ]);
    return uids.map((uid, i) => (lastRows[i]
        ? players.buildIdentity(uid, lastRows[i], history.get(String(uid)))
        : {
            uid: String(uid), nick: '', previous_nicks: [], squadron_name: '', squadron_long_name: '',
            squadron_clan_id: null, previous_squadron_names: [],
        }));
}

function withTotals(identity, t) {
    const n = (key) => (t ? t[key] || 0 : 0);
    return {
        ...identity,
        total_kills: n('kills'),
        ground_kills: n('ground_kills'),
        air_kills: n('air_kills'),
        total_battles: n('battles'),
        win_rate: winRate1(n('wins'), n('battles')),
        wins: n('wins'),
        deaths: n('deaths'),
        assists: n('assists'),
        captures: n('captures'),
        kdr: kdr1(n('kills'), n('deaths')),
    };
}

// Old route, same reply shape. Each result now also has total_kills,
// total_battles and win_rate (all time).
router.get('/search/:nickname', async (req, res) => {
    const term = String(req.params.nickname || '').trim();
    if (!term) return fail(res, 400, 'Nickname parameter is required');
    await players.ensureLoaded();
    const body = await cached(`search_${term.toLowerCase()}`, 60 * 1000, async () => {
        const uids = players.search(term, 50);
        const [ids, totals] = await Promise.all([identities(uids), totalsFor(uids)]);
        const results = ids.map((id) => withTotals(id, totals.get(id.uid)));
        return { search_term: term, results, total_found: results.length, limited_to: 50 };
    });
    send(res, body);
});

// Light search for search boxes: no name history, at most 25 rows.
// clan_id= limits the hits to the current members of one squadron. With
// clan_id, q can be empty and limit goes up to 100.
// uids=1,2,3 (up to 25) gives those players and ignores q.
router.get('/players/search', async (req, res) => {
    if (req.query.uids) {
        const uids = [...new Set(String(req.query.uids).split(','))].filter((u) => /^\d+$/.test(u)).slice(0, 25);
        await players.ensureLoaded();
        const totals = await totalsFor(uids);
        return send(res, {
            uids,
            results: uids.map((uid) => {
                const id = players.displayIdentity(uid);
                return withTotals({ uid, nick: id.nick, squadron_name: id.tag_name || '', squadron_clan_id: id.clan_id }, totals.get(uid));
            }),
        });
    }
    const term = String(req.query.q || '').trim();
    const clanId = /^\d+$/.test(String(req.query.clan_id || '')) ? Number(req.query.clan_id) : null;
    if (clanId == null && term.length < 2) return fail(res, 400, 'q must have 2 or more characters');
    const limit = Math.min(clanId == null ? 25 : 100, Math.max(1, parseInt(req.query.limit, 10) || 10));
    await players.ensureLoaded();
    const body = await cached(`psearch_${term.toLowerCase()}_${limit}_${clanId}`, 60 * 1000, async () => {
        const seen = new Map();
        const keep = clanId == null ? null : (uid) => {
            if (!seen.has(uid)) seen.set(uid, players.displayIdentity(uid).clan_id === clanId);
            return seen.get(uid);
        };
        const uids = players.search(term, limit, keep);
        const totals = await totalsFor(uids);
        return {
            q: term,
            clan_id: clanId,
            results: uids.map((uid) => {
                const id = players.displayIdentity(uid);
                const t = totals.get(uid);
                return withTotals({ uid, nick: id.nick, squadron_name: id.tag_name || '', squadron_clan_id: id.clan_id }, t);
            }),
        };
    });
    send(res, body);
});

router.get('/player/:uid', async (req, res) => {
    const uid = String(req.params.uid);
    const f = parseDateFilters(req.query);
    await players.ensureLoaded();
    const body = await cached(`player_${uid}_${f.key}`, ttlFor(f, 60 * 1000), async () => {
        const last = await players.lastGame(uid);
        if (!last) return null;
        const src = statsSource(f, [{ sql: 'uid = ?', params: [uid] }]);
        const [vehicleRows, history, ratingStats, bench] = await Promise.all([
            db.all(`SELECT NULLIF(vehicle_internal, '') AS vehicle_internal, MAX(vehicle) AS vehicle, ${SUMS}
                    FROM ${src.sql} GROUP BY vehicle_internal ORDER BY vehicle_internal`, src.params),
            players.squadronHistory([uid]),
            performance.playerStats(f, [uid]),
            performance.benchmarks(f),
        ]);
        const identity = players.buildIdentity(uid, last, history.get(uid));
        const vehicles = vehicleRows.map((r) => ({
            vehicle_internal: r.vehicle_internal,
            vehicle: normalizeVehicleName(r.vehicle),
            stats: {
                ground_kills: r.ground_kills,
                air_kills: r.air_kills,
                assists: r.assists,
                captures: r.captures,
                deaths: r.deaths,
                wins: r.wins,
                losses: r.battles - r.wins,
                total_battles: r.battles,
                win_rate: (r.battles > 0 ? (r.wins / r.battles) * 100 : 0).toFixed(1),
            },
        }));
        return {
            date_filter: f.meta(),
            ...identity,
            performance: performance.score(ratingStats.get(uid) || { games: 0 }, bench.players),
            vehicles,
            total_vehicles: vehicles.length,
        };
    });
    if (!body) return fail(res, 404, 'Player not found', { uid });
    send(res, body);
});

// Every game by default (old reply). limit/offset page it; total_games
// gives the full count when paged.
router.get('/player/:uid/games', async (req, res) => {
    const uid = String(req.params.uid);
    const f = parseDateFilters(req.query);
    const page = paging(req.query, 2000, 5000);
    const last = await players.lastGame(uid);
    if (!last) return fail(res, 404, 'Player not found', { uid });
    const t = timeClause(f);
    const limitSql = page.limit != null ? ' LIMIT ? OFFSET ?' : '';
    const rows = await db.all(
        `SELECT session_id, squadron_name, vehicle_internal, vehicle, ground_kills, air_kills, assists,
                captures, deaths, victor_bool AS result, endtime_unix
         FROM player_games_hist WHERE UID = ?${t.clause}
         ORDER BY endtime_unix DESC, session_id DESC${limitSql}`,
        [uid, ...t.params, ...(page.limit != null ? [page.limit, page.offset] : [])]);
    const body = {
        date_filter: f.meta(),
        uid,
        nick: last.nick,
        squadron_name: last.squadron_name,
        games: rows.map((r) => ({
            session_id: r.session_id,
            vehicle_internal: r.vehicle_internal,
            vehicle: normalizeVehicleName(r.vehicle),
            squadron_name: r.squadron_name,
            timestamp: r.endtime_unix || 0,
            stats: {
                ground_kills: r.ground_kills || 0,
                air_kills: r.air_kills || 0,
                assists: r.assists || 0,
                captures: r.captures || 0,
                deaths: r.deaths || 0,
            },
            result: r.result || 'Unknown',
        })),
        total_games_returned: rows.length,
    };
    if (page.limit != null) {
        const c = await db.get(`SELECT COUNT(*) AS n FROM player_games_hist WHERE UID = ?${t.clause}`, [uid, ...t.params]);
        Object.assign(body, { total_games: c.n, limit: page.limit, offset: page.offset });
    }
    send(res, body);
});

router.get('/player/:uid/history', async (req, res) => {
    const uid = String(req.params.uid);
    const f = parseDateFilters(req.query);
    const src = statsSource(f, [{ sql: 'uid = ?', params: [uid] }]);
    const rows = await db.all(
        `SELECT date(day * 86400, 'unixepoch') AS period, SUM(battles) AS battles,
                ROUND(SUM(wins) * 100.0 / NULLIF(SUM(battles), 0), 1) AS win_rate,
                ROUND(CAST(SUM(ground_kills + air_kills) AS REAL) / MAX(SUM(deaths), 1), 2) AS kdr
         FROM ${src.sql} GROUP BY day ORDER BY day`, src.params);
    send(res, { date_filter: f.meta(), uid, days_with_battles_only: true, history: rows });
});

module.exports = router;
