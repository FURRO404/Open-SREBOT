const { db, cached } = require('../lib/core');
const { parseDateFilters, timeClause, placeholders } = require('../lib/stats');
const squadrons = require('../lib/squadrons');
const players = require('../lib/players');
const seasonsUtil = require('../shared/seasons');
const m = require('../lib/matches');
const { send, fail, router: makeRouter } = require('../lib/core');

const router = makeRouter();
const HEX = /^[0-9a-fA-F]+$/;
const FINISHED = { maxAge: 3600, swr: 86400 };

router.get('/live', async (req, res) => {
    const f = parseDateFilters(req.query);
    const limit = parseInt(req.query.limit, 10) || 15;
    if (limit > 200) return fail(res, 400, 'Limit cannot exceed 200');
    await squadrons.ensureLoaded();
    const t = timeClause(f);
    const rows = await db.all(
        `SELECT ${m.MATCH_COLUMNS} FROM match_summary WHERE 1=1${t.clause}
         ORDER BY endtime_unix DESC LIMIT ?`, [...t.params, limit]);
    const matches = rows.map((r) => m.formatMatchRow(r));
    send(res, { date_filter: f.meta(), total_matches: matches.length, limit, matches }, { maxAge: 15, swr: 60 });
});

router.get('/match/:sid', async (req, res) => {
    const sid = req.params.sid;
    if (!HEX.test(sid)) return fail(res, 400, 'Invalid session ID format. Must be hexadecimal.');
    const f = parseDateFilters(req.query);
    await squadrons.ensureLoaded();
    const t = timeClause(f);
    const row = await db.get(`SELECT ${m.MATCH_COLUMNS} FROM match_summary WHERE session_id = ?${t.clause}`, [sid, ...t.params]);
    if (!row) return fail(res, 404, 'Match not found', { session_id: sid });
    const base = m.formatMatchRow(row);
    send(res, {
        date_filter: f.meta(),
        session_id: base.session_id,
        map_name: base.map_name,
        endtime_unix: base.endtime_unix,
        endtime_iso: base.endtime_iso,
        mode: row.game_type || '',
        winning_squadron: base.winning_squadron,
        losing_squadron: base.losing_squadron,
        winning_tag: base.winning_tag,
        losing_tag: base.losing_tag,
        winning_team: base.winning_team,
        losing_team: base.losing_team,
        game_type: base.game_type,
        replay_available: m.replayAvailable(sid),
    }, FINISHED);
});

router.get('/match/:sid/replay', async (req, res) => {
    const sid = req.params.sid;
    if (!HEX.test(sid)) return fail(res, 400, 'Invalid session ID format.');
    const data = await m.readReplay(sid);
    if (!data) return send(res, { available: false, session_id: sid }, { maxAge: 60 });
    send(res, {
        available: true,
        session_id: sid,
        map: data.map || null,
        mode: data.mode || null,
        duration: data.duration || null,
        draw: data.draw || false,
        chat_log: data.chat_log || [],
        battle_log: data.battle_log || [],
        teams: data.teams || [],
        winning_team_squadron: data.winning_team_squadron || null,
        losing_team_squadron: data.losing_team_squadron || null,
    }, FINISHED);
});

// The reply holds the replay without its per-entity tracks. Use
// /api/match/:sid/replay for the logs and the replay viewer for tracks.
router.get('/match/:sid/scoreboard', async (req, res) => {
    const sid = req.params.sid;
    if (!HEX.test(sid)) return fail(res, 400, 'Invalid session ID format.');
    await squadrons.ensureLoaded();
    const ctx = await m.scoreboardContext(sid);
    if (!ctx) return fail(res, 404, 'Match not found', { session_id: sid });
    send(res, {
        session_id: ctx.session_id,
        match_details: ctx.match_details,
        map_name: ctx.map_name,
        game_type: ctx.game_type,
        mode: ctx.game_type || (ctx.replay && ctx.replay.mode) || null,
        winner: ctx.winner,
        loser: ctx.loser,
        is_draw: ctx.is_draw,
        teams: ctx.teams,
        wl: ctx.wl,
        points_diffs: ctx.points_diffs,
        replay: ctx.replay,
    }, { maxAge: 60 });
});

// players=0 leaves out the per-player lists (the games page lists matches).
router.get('/games/search', async (req, res) => {
    const { player, map, squadron, time_from: timeFrom, time_to: timeTo } = req.query;
    const limit = Math.min(200, parseInt(req.query.limit, 10) || 50);
    const full = !(req.query.players === '0' || req.query.players === 'false');
    await squadrons.ensureLoaded();

    const where = [];
    const params = [];
    if (player) {
        let uids;
        if (/^\d+$/.test(player)) {
            uids = [player];
        } else {
            await players.ensureLoaded();
            uids = players.findByNick(player).slice(0, 500);
        }
        if (!uids.length) return send(res, { total_matches: 0, matches: [] });
        const sessions = await db.all(
            `SELECT session_id, MAX(endtime_unix) AS t FROM player_games_hist WHERE UID IN (${placeholders(uids)})
             GROUP BY session_id ORDER BY t DESC LIMIT ?`, [...uids, limit]);
        if (!sessions.length) return send(res, { total_matches: 0, matches: [] });
        where.push(`session_id IN (${placeholders(sessions)})`);
        params.push(...sessions.map((s) => s.session_id));
    }
    if (map) { where.push('map_name = ?'); params.push(map); }
    if (squadron) {
        const filter = squadrons.resolveFilter(squadron);
        if (filter.clanId != null) {
            where.push('(winning_clan_id = ? OR losing_clan_id = ? OR winning_sq LIKE ? COLLATE NOCASE OR losing_sq LIKE ? COLLATE NOCASE)');
            params.push(filter.clanId, filter.clanId, `%${squadron}%`, `%${squadron}%`);
        } else {
            where.push('(winning_sq LIKE ? COLLATE NOCASE OR losing_sq LIKE ? COLLATE NOCASE)');
            params.push(`%${squadron}%`, `%${squadron}%`);
        }
    }
    if (timeFrom) { where.push('endtime_unix >= ?'); params.push(parseInt(timeFrom, 10)); }
    if (timeTo) { where.push('endtime_unix <= ?'); params.push(parseInt(timeTo, 10)); }

    const rows = await db.all(
        `SELECT ${m.MATCH_COLUMNS} FROM match_summary${where.length ? ` WHERE ${where.join(' AND ')}` : ''}
         ORDER BY endtime_unix DESC LIMIT ?`, [...params, limit]);
    const matches = rows.map((r) => m.formatMatchRow(r, full));
    send(res, { total_matches: matches.length, matches }, { maxAge: 30 });
});

router.get('/maps', async (req, res) => {
    const body = await cached('maps', 60 * 60 * 1000, async () => {
        const rows = await db.all('SELECT DISTINCT map_name FROM match_summary WHERE map_name IS NOT NULL');
        const seen = new Map();
        for (const r of rows) {
            const clean = String(r.map_name || '').trim().replace(/^\s*\[[^\]]+\]\s*/, '').trim();
            if (clean && !seen.has(clean.toLowerCase())) seen.set(clean.toLowerCase(), clean);
        }
        return { maps: [...seen.values()].sort((a, b) => a.localeCompare(b)) };
    });
    send(res, body, { maxAge: 3600 });
});

router.get('/seasons', async (req, res) => {
    send(res, seasonsUtil.getSeasonDetails(), { maxAge: 600 });
});

module.exports = router;
