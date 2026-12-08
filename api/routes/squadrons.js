const fs = require('fs');
const path = require('path');
const zlib = require('zlib');
const { promisify } = require('util');
const { config, db, squadronsDb, cached, log } = require('../lib/core');
const { parseDateFilters, timeClause, ttlFor, statsSource, SUMS, winRate1, kdr1, round1, placeholders } = require('../lib/stats');
const squadrons = require('../lib/squadrons');
const { performance } = require('../lib/stats');
const { normalizeVehicleName, vehicleType, COMP_TYPE_ORDER } = require('../lib/vehicles');
const { send, fail, paging, router: makeRouter } = require('../lib/core');

const gunzip = promisify(zlib.gunzip);
const router = makeRouter();

function listParam(value) {
    if (value === undefined || value === null) return [];
    return (Array.isArray(value) ? value : [value])
        .flatMap((v) => String(v).split(',')).map((v) => v.trim()).filter(Boolean);
}

// ─── Resolve ────────────────────────────────────────────────────────────

router.get('/squadrons/resolve', async (req, res) => {
    await squadrons.ensureLoaded();
    const shorts = listParam(req.query.short ?? req.query.shorts);
    const tags = listParam(req.query.tag ?? req.query.tags);
    const longs = listParam(req.query.long ?? req.query.longs);
    // name= also finds renamed squadrons: the directory first, then the alias
    // and name history tables, then the last game with that squadron name.
    const names = listParam(req.query.name ?? req.query.names);
    if (!shorts.length && !tags.length && !longs.length && !names.length) {
        return fail(res, 400, 'At least one short, tag, long, or name value is required');
    }

    const results = [];
    const seen = new Set();
    const append = (r) => {
        const key = r.resolved
            ? `clan:${String(r.clan_id ?? r.short_name ?? r.tag_name).toLowerCase()}`
            : `input:${r.input.toLowerCase()}`;
        if (seen.has(key)) return;
        seen.add(key);
        results.push(r);
    };
    for (const [list, by] of [[shorts, 'short_name'], [tags, 'tag_name'], [longs, 'long_name']]) {
        for (const v of list) append(squadrons.formatResolution(v, squadrons.find(v), by));
    }

    const fromClanId = (key, clanId, via) => {
        const row = squadrons.clanRow(clanId);
        const r = squadrons.formatResolution(key, row, 'name');
        if (!row) Object.assign(r, { resolved: true, clan_id: clanId, long_name: null });
        r.via = via;
        return r;
    };
    for (const key of names) {
        const hit = squadrons.find(key);
        if (hit && hit.clan_id != null) {
            append({ ...squadrons.formatResolution(key, hit, 'name'), via: 'squadrons_data' });
            continue;
        }
        const alias = await squadronsDb.get(
            'SELECT clan_id FROM squadron_name_aliases WHERE name = ? COLLATE NOCASE ORDER BY last_seen DESC LIMIT 1', [key])
            .catch(() => null);
        if (alias && alias.clan_id != null) { append(fromClanId(key, alias.clan_id, 'name_aliases')); continue; }
        const hist = await squadronsDb.get(
            'SELECT clan_id FROM squadron_name_history WHERE long_name = ? COLLATE NOCASE ORDER BY last_seen DESC LIMIT 1', [key])
            .catch(() => null);
        if (hist && hist.clan_id != null) { append(fromClanId(key, hist.clan_id, 'name_history')); continue; }
        // Exact name on the raw index first; any case on the smaller day table.
        const game = await db.get(
            `SELECT clan_id FROM player_games_hist WHERE squadron_name = ? AND clan_id IS NOT NULL
             ORDER BY endtime_unix DESC LIMIT 1`, [key])
            || await db.get(
                `SELECT clan_id FROM pgh_day WHERE squadron_name = ? COLLATE NOCASE AND clan_id <> 0
                 ORDER BY day DESC LIMIT 1`, [key]).catch(() => null);
        append(game ? fromClanId(key, game.clan_id, 'player_games_hist') : squadrons.formatResolution(key, null, 'name'));
    }
    send(res, {
        requested: { shorts, tags, longs, names },
        total_requested: shorts.length + tags.length + longs.length + names.length,
        total_found: results.filter((r) => r.resolved).length,
        results,
    });
});

// ─── Recent comps (COMPS/<TAG>.json from the bot) ───────────────────────

router.get('/squadrons/:name/comps', async (req, res) => {
    const name = String(req.params.name).toUpperCase();
    const windowSeconds = Math.max(0, parseInt(req.query.window_seconds, 10) || 3600);
    const limit = Math.max(1, Math.min(50, parseInt(req.query.limit, 10) || 10));
    let data;
    try {
        data = JSON.parse(await fs.promises.readFile(path.join(config.COMPS_PATH, `${name}.json`), 'utf-8'));
    } catch (err) {
        if (err.code === 'ENOENT') return fail(res, 404, 'Comp history not found', { squadron: name });
        throw err;
    }
    const now = Math.floor(Date.now() / 1000);
    const order = Object.fromEntries(COMP_TYPE_ORDER.map((c, i) => [c, i]));
    const comps = Object.entries(data || {}).map(([key, comp]) => {
        const reg = Number((comp && comp.reg) || 0);
        const upd = Number((comp && comp.upd) || 0);
        const lastSeen = upd || reg;
        const list = (comp && comp.Players) || [];
        const counts = {};
        for (const p of list) {
            const code = vehicleType(p && p.vehicle_internal);
            counts[code] = (counts[code] || 0) + 1;
        }
        const notation = COMP_TYPE_ORDER.filter((c) => counts[c] > 0).map((c) => `${counts[c]}${c}`).join(' / ') || 'None';
        const playersOut = [...list].sort((a, b) =>
            ((order[vehicleType(a && a.vehicle_internal)] ?? 99) - (order[vehicleType(b && b.vehicle_internal)] ?? 99))
            || String((a && a.nick) || '').localeCompare(String((b && b.nick) || '')))
            .map((p) => ({
                uid: p && (p.uid ?? p.UID) != null ? String(p.uid ?? p.UID) : null,
                nick: String((p && p.nick) || '').trim(),
                vehicle_internal: (p && p.vehicle_internal) || null,
                vehicle: normalizeVehicleName(String((p && (p.vehicle || p.vehicle_internal)) || '').trim()),
            }));
        return { comp_key: key, reg, upd, last_seen: lastSeen, age_seconds: now - lastSeen, players: playersOut, notation };
    })
        .filter((c) => c.last_seen && c.age_seconds <= windowSeconds)
        .sort((a, b) => (b.last_seen - a.last_seen) || (b.reg - a.reg))
        .slice(0, limit);
    send(res, {
        squadron: name,
        window_seconds: windowSeconds,
        limit,
        total_available: Object.keys(data || {}).length,
        total_recent: comps.length,
        comps,
    }, { maxAge: 30 });
});

// ─── Profile ────────────────────────────────────────────────────────────

// Member points at the end of the range, from the hourly snapshot.
async function pointsSnapshot(clanId, longName, endTs) {
    const row = await squadronsDb.get(
        clanId
            ? 'SELECT clan_pts, total_score FROM squadrons_points WHERE clan_id = ? AND unix_time <= ? ORDER BY unix_time DESC LIMIT 1'
            : 'SELECT clan_pts, total_score FROM squadrons_points WHERE long_name = ? AND unix_time <= ? ORDER BY unix_time DESC LIMIT 1',
        [clanId || longName, endTs]);
    if (!row || !row.clan_pts) return null;
    try {
        const buf = Buffer.isBuffer(row.clan_pts) ? row.clan_pts : Buffer.from(row.clan_pts, 'binary');
        const parsed = JSON.parse((await gunzip(buf)).toString('utf8'));
        return Array.isArray(parsed) && parsed[0] && typeof parsed[0] === 'object'
            ? { members: parsed[0], total: row.total_score } : null;
    } catch (err) {
        log.warn('Bad squadron points snapshot', { clanId, error: err.message });
        return null;
    }
}

// Matches and wins for a squadron (match count, not player-games).
async function matchCounts(f, filter) {
    const t = timeClause(f);
    if (filter.clanId != null) {
        return db.get(
            `SELECT COUNT(*) AS battles, SUM(winning_clan_id = ?) AS wins FROM match_summary
             WHERE (winning_clan_id = ? OR losing_clan_id = ?)${t.clause}`,
            [filter.clanId, filter.clanId, filter.clanId, ...t.params]);
    }
    const ph = placeholders(filter.variants);
    return db.get(
        `SELECT COUNT(*) AS battles, SUM(winning_sq IN (${ph})) AS wins FROM match_summary
         WHERE (winning_sq IN (${ph}) OR losing_sq IN (${ph}))${t.clause}`,
        [...filter.variants, ...filter.variants, ...filter.variants, ...t.params]);
}

const attrWhere = (filter) => (filter.clanId != null
    ? [{ sql: 'clan_id = ?', params: [filter.clanId] }]
    : [{ sql: `squadron_name IN (${placeholders(filter.variants)})`, params: filter.variants }]);

function emptySummary(points) {
    return {
        player_count: 0, total_kills: 0, ground_kills: 0, air_kills: 0, total_battles: 0, wins: 0,
        win_rate: 0, kdr: 0, deaths: 0, assists: 0, captures: 0, points,
    };
}

async function buildProfile(name, f) {
    await squadrons.ensureLoaded();
    const filter = squadrons.resolveFilter(name);
    const row = filter.row;
    const canonical = row ? row.long_name : name;
    const tagName = row ? row.tag_name : name;
    const clanId = row ? row.clan_id : null;
    const totalPoints = row ? row.clanrating || 0 : 0;

    const [members, snapshot] = await Promise.all([
        clanId ? squadronsDb.all('SELECT uid, nick, points FROM squadron_members WHERE clan_id = ?', [clanId]) : [],
        f.end ? pointsSnapshot(clanId, canonical, f.end) : null,
    ]);
    if (!members.length) {
        return {
            date_filter: f.meta(), tag_name: tagName, long_name: canonical,
            squadron_summary: emptySummary({ total_points: totalPoints, has_points_data: totalPoints > 0 }),
            players: [],
            message: `Squadron '${name}' not found or has no members`,
        };
    }
    const uids = members.map((m) => String(m.uid));
    const src = statsSource(f, attrWhere(filter));
    let [statRows, sums, counts, vehicleRows] = await Promise.all([
        db.all(`SELECT uid, ${SUMS} FROM ${src.sql} WHERE uid IN (${placeholders(uids)}) GROUP BY uid`, [...src.params, ...uids]),
        db.get(`SELECT ${SUMS} FROM ${src.sql}`, src.params),
        matchCounts(f, filter),
        db.all(`SELECT vehicle_internal, MAX(vehicle) AS vehicle, ${SUMS} FROM ${src.sql}
                WHERE vehicle_internal <> '' GROUP BY vehicle_internal ORDER BY battles DESC, kills DESC`, src.params),
    ]);
    // No games under this squadron and no date filter: show the members'
    // games in any squadron.
    if (!f.hasFilter && !statRows.some((r) => r.battles > 0)) {
        const anySrc = statsSource(f, [{ sql: `uid IN (${placeholders(uids)})`, params: uids }]);
        statRows = await db.all(`SELECT uid, ${SUMS} FROM ${anySrc.sql} GROUP BY uid`, anySrc.params);
        sums = await db.get(`SELECT ${SUMS} FROM ${anySrc.sql}`, anySrc.params);
        counts = await db.get(
            `SELECT COUNT(DISTINCT session_id) AS battles,
                    COUNT(DISTINCT CASE WHEN UPPER(victor_bool) = 'WIN' THEN session_id END) AS wins
             FROM player_games_hist WHERE UID IN (${placeholders(uids)})`, uids);
    }

    const byUid = new Map(statRows.map((r) => [String(r.uid), r]));
    const histMembers = snapshot ? snapshot.members : null;
    const histTotal = snapshot && typeof snapshot.total === 'number' ? snapshot.total : null;
    const playersOut = members.map((m) => {
        const uid = String(m.uid);
        const s = byUid.get(uid);
        const kills = s ? s.kills || 0 : 0;
        const battles = s ? s.battles || 0 : 0;
        let sqbPoints = m.points || 0;
        if (f.end) {
            const entry = histMembers ? histMembers[uid] : null;
            sqbPoints = entry && typeof entry === 'object' ? Number(entry.points) || 0 : (typeof entry === 'number' ? entry : 0);
        }
        return {
            uid,
            nick: m.nick || '',
            sqb_points: sqbPoints,
            total_kills: kills,
            ground_kills: s ? s.ground_kills || 0 : 0,
            air_kills: s ? s.air_kills || 0 : 0,
            total_battles: battles,
            wins: s ? s.wins || 0 : 0,
            win_rate: winRate1(s ? s.wins || 0 : 0, battles),
            kdr: kdr1(kills, s ? s.deaths || 0 : 0),
            kps: battles > 0 ? parseFloat((kills / battles).toFixed(2)) : 0,
            deaths: s ? s.deaths || 0 : 0,
            assists: s ? s.assists || 0 : 0,
            captures: s ? s.captures || 0 : 0,
        };
    });

    const [bench, playerRatings, squadRatings] = await Promise.all([
        performance.benchmarks(f),
        performance.playerStats(f, uids),
        clanId ? performance.squadronStats(f, [clanId]) : new Map(),
    ]);
    for (const p of playersOut) p.performance = performance.score(playerRatings.get(p.uid) || { games: 0 }, bench.players);
    playersOut.sort((a, b) => (b.performance - a.performance) || (b.total_kills - a.total_kills));

    const sq = {
        kills: (sums && sums.kills) || 0,
        deaths: (sums && sums.deaths) || 0,
        battles: (counts && counts.battles) || 0,
        wins: (counts && counts.wins) || 0,
    };
    const active = playersOut.filter((p) => p.total_battles > 0);
    const squadRating = squadRatings.get(Number(clanId));
    const ratingSource = squadRating && squadRating.games > 0 ? squadRating : {
        games: sq.battles, kills: sq.kills, assists: (sums && sums.assists) || 0,
        captures: (sums && sums.captures) || 0, deaths: sq.deaths, wins: sq.wins, heavy: 0,
    };

    return {
        date_filter: f.meta(),
        clan_id: clanId,
        tag_name: tagName,
        short_name: row ? row.short_name || tagName : tagName,
        long_name: canonical,
        squadron_summary: {
            player_count: row ? row.members || 0 : 0,
            total_kills: sq.kills,
            ground_kills: (sums && sums.ground_kills) || 0,
            air_kills: (sums && sums.air_kills) || 0,
            total_battles: sq.battles,
            wins: sq.wins,
            win_rate: winRate1(sq.wins, sq.battles),
            kdr: kdr1(sq.kills, sq.deaths),
            kps: active.length ? parseFloat((active.reduce((n, p) => n + p.kps, 0) / active.length).toFixed(2)) : 0,
            deaths: sq.deaths,
            assists: (sums && sums.assists) || 0,
            captures: (sums && sums.captures) || 0,
            performance: performance.score(ratingSource, bench.squadrons),
            points: f.end
                ? { total_points: histTotal != null ? histTotal : 0, has_points_data: histTotal != null && histTotal > 0 }
                : { total_points: totalPoints, has_points_data: totalPoints > 0 },
        },
        players: playersOut,
        vehicles: vehicleRows.map((r) => ({
            vehicle_internal: r.vehicle_internal,
            vehicle: normalizeVehicleName(r.vehicle) || r.vehicle_internal,
            total_kills: r.kills,
            ground_kills: r.ground_kills,
            air_kills: r.air_kills,
            total_battles: r.battles,
            wins: r.wins,
            win_rate: r.battles > 0 ? round1((r.wins / r.battles) * 100) : 0,
            kdr: r.deaths > 0 ? round1(r.kills / r.deaths) : r.kills,
            deaths: r.deaths,
            assists: r.assists,
            captures: r.captures,
        })),
    };
}

// vehicles=0 leaves out the per-vehicle list (the site does not show it).
router.get('/squadrons/:name', async (req, res) => {
    const name = String(req.params.name);
    const f = parseDateFilters(req.query);
    const body = await cached(`squadron_${name.toLowerCase()}_${f.key}`, ttlFor(f), () => buildProfile(name, f));
    if (req.query.vehicles === '0' || req.query.vehicles === 'false') {
        const { vehicles, ...rest } = body;
        return send(res, rest);
    }
    send(res, body);
});

// ─── History ────────────────────────────────────────────────────────────

router.get('/squadrons/:name/history', async (req, res) => {
    const name = String(req.params.name);
    const body = await cached(`squadron_history_${name.toLowerCase()}`, 5 * 60 * 1000, async () => {
        await squadrons.ensureLoaded();
        const filter = squadrons.resolveFilter(name);
        const all = { start: null, end: null };
        const src = statsSource(all, attrWhere(filter));
        const matchWhere = filter.clanId != null
            ? { sql: '(winning_clan_id = ? OR losing_clan_id = ?)', params: [filter.clanId, filter.clanId] }
            : { sql: `(winning_sq IN (${placeholders(filter.variants)}) OR losing_sq IN (${placeholders(filter.variants)}))`, params: [...filter.variants, ...filter.variants] };
        const [days, matchDays, rating] = await Promise.all([
            db.all(`SELECT day, ROUND(SUM(wins) * 100.0 / NULLIF(SUM(battles), 0), 1) AS win_rate,
                           ROUND(CAST(SUM(ground_kills + air_kills) AS REAL) / MAX(SUM(deaths), 1), 2) AS kdr
                    FROM ${src.sql} GROUP BY day ORDER BY day`, src.params),
            db.all(`SELECT endtime_unix / 86400 AS day, COUNT(*) AS battles FROM match_summary
                    WHERE ${matchWhere.sql} GROUP BY 1`, matchWhere.params),
            squadronsDb.all(
                filter.clanId != null
                    ? 'SELECT unix_time, total_score FROM squadrons_points WHERE clan_id = ? ORDER BY unix_time'
                    : 'SELECT unix_time, total_score FROM squadrons_points WHERE long_name = ? ORDER BY unix_time',
                [filter.clanId != null ? filter.clanId : (filter.row ? filter.row.long_name : name)]).catch(() => []),
        ]);
        const battles = new Map(matchDays.map((r) => [r.day, r.battles]));
        return {
            history: days.map((d) => ({
                period: new Date(d.day * 86400 * 1000).toISOString().slice(0, 10),
                battles: battles.get(d.day) || 0,
                win_rate: d.win_rate,
                kdr: d.kdr,
            })),
            rating_hourly: rating.map((r) => ({ t: r.unix_time, rating: r.total_score })),
        };
    });
    send(res, body);
});

// ─── Games ──────────────────────────────────────────────────────────────

router.get('/squadrons/:name/games', async (req, res) => {
    const name = String(req.params.name);
    const f = parseDateFilters(req.query);
    const page = paging(req.query, 2000, 5000);
    await squadrons.ensureLoaded();
    const filter = squadrons.resolveFilter(name);
    const row = filter.row;
    const attr = filter.clanId != null
        ? { sql: 'p.clan_id = ?', params: [filter.clanId] }
        : { sql: `p.squadron_name IN (${placeholders(filter.variants)})`, params: filter.variants };
    const t = timeClause(f, 'p.endtime_unix');
    const rows = await db.all(
        `SELECT p.session_id, MAX(p.endtime_unix) AS endtime_unix, GROUP_CONCAT(DISTINCT p.nick) AS players,
                COUNT(DISTINCT p.UID) AS player_count, SUM(p.ground_kills) AS ground_kills,
                SUM(p.air_kills) AS air_kills, SUM(p.assists) AS assists, SUM(p.captures) AS captures,
                SUM(p.deaths) AS deaths,
                CASE WHEN SUM(CASE WHEN UPPER(p.victor_bool) = 'WIN' THEN 1 ELSE 0 END) * 2 > COUNT(*)
                     THEN 'Win' ELSE 'Loss' END AS result,
                ms.map_name
         FROM player_games_hist p LEFT JOIN match_summary ms ON ms.session_id = p.session_id
         WHERE ${attr.sql}${t.clause}
         GROUP BY p.session_id ORDER BY endtime_unix DESC LIMIT ? OFFSET ?`,
        [...attr.params, ...t.params, page.limit, page.offset]);
    send(res, {
        tag_name: row ? row.tag_name : name,
        long_name: row ? row.long_name : name,
        games: rows.map((r) => ({
            session_id: r.session_id,
            timestamp: r.endtime_unix || 0,
            map_name: r.map_name || null,
            players: r.players || '',
            player_count: r.player_count || 0,
            stats: {
                ground_kills: r.ground_kills || 0, air_kills: r.air_kills || 0, assists: r.assists || 0,
                captures: r.captures || 0, deaths: r.deaths || 0,
            },
            result: r.result || 'Unknown',
        })),
        total_games_returned: rows.length,
        limit: page.limit,
        offset: page.offset,
    });
});

module.exports = router;
