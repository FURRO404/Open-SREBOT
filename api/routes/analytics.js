const fs = require('fs');
const path = require('path');
const { db, bg, cached, config, log } = require('../lib/core');
const { DAY, statsSource, SUMS, pct10, placeholders } = require('../lib/stats');
const squadrons = require('../lib/squadrons');
const players = require('../lib/players');
const seasonsUtil = require('../shared/seasons');
const { normalizeMapName } = require('../lib/matches');
const { normalizeVehicleName, vehicleType, compNotation } = require('../lib/vehicles');
const { send, fail, router: makeRouter } = require('../lib/core');

const router = makeRouter();
const ANALYTICS_TTL = 5 * 60 * 1000;

// These routes take ?start_date / ?end_date as unix seconds (0 = open).
function range(query) {
    const start = parseInt(query.start_date, 10) || 0;
    const end = parseInt(query.end_date, 10) || 0;
    const parts = [];
    const params = [];
    if (start) { parts.push('endtime_unix >= ?'); params.push(start); }
    if (end) { parts.push('endtime_unix <= ?'); params.push(end); }
    return {
        start, end,
        key: `${start}_${end}`,
        filters: { start: start || null, end: end || null },
        clause: (alias = '') => parts.map((p) => ` AND ${alias}${p}`).join(''),
        params,
    };
}

// ─── Squadron analytics ─────────────────────────────────────────────────

// match_summary rows for a squadron. clan_id when the row has it; the name
// forms for rows from before the clan_id migration.
function matchWhere(filter) {
    const parts = [];
    const params = [];
    if (filter.clanId != null) {
        parts.push('winning_clan_id = ?', 'losing_clan_id = ?');
        params.push(filter.clanId, filter.clanId);
    }
    if (filter.variants.length) {
        const ph = placeholders(filter.variants);
        const guard = filter.clanId != null ? '(winning_clan_id IS NULL OR losing_clan_id IS NULL) AND ' : '';
        parts.push(`(${guard}(winning_sq IN (${ph}) OR losing_sq IN (${ph})))`);
        params.push(...filter.variants, ...filter.variants);
    }
    return parts.length ? { clause: `(${parts.join(' OR ')})`, params } : { clause: '0', params: [] };
}

function pghWhere(filter, alias = 'p.') {
    const parts = [];
    const params = [];
    if (filter.clanId != null) { parts.push(`${alias}clan_id = ?`); params.push(filter.clanId); }
    if (filter.variants.length) {
        const guard = filter.clanId != null ? `${alias}clan_id IS NULL AND ` : '';
        parts.push(`(${guard}${alias}squadron_name IN (${placeholders(filter.variants)}))`);
        params.push(...filter.variants);
    }
    return parts.length ? { clause: `(${parts.join(' OR ')})`, params } : { clause: '0', params: [] };
}

function outcome(row, filter, variants) {
    const win = filter.clanId != null && row.winning_clan_id != null
        ? Number(row.winning_clan_id) === filter.clanId
        : Boolean(row.winning_sq && variants.has(row.winning_sq));
    if (win) return 'win';
    const loss = filter.clanId != null && row.losing_clan_id != null
        ? Number(row.losing_clan_id) === filter.clanId
        : Boolean(row.losing_sq && variants.has(row.losing_sq));
    return loss ? 'loss' : 'unknown';
}

async function squadronMatches(sq, r, columns) {
    await squadrons.ensureLoaded();
    const filter = squadrons.resolveFilter(sq);
    const w = matchWhere(filter);
    const rows = await db.all(
        `SELECT ${columns}, winning_sq, losing_sq, winning_clan_id, losing_clan_id FROM match_summary
         WHERE ${w.clause}${r.clause()}`, [...w.params, ...r.params]);
    const variants = new Set(filter.variants);
    return rows.map((row) => ({ ...row, outcome: outcome(row, filter, variants) }));
}

function winTable(map) {
    return Object.values(map).map((s) => ({ ...s, total: s.wins + s.losses, win_rate: pct10(s.wins, s.wins + s.losses) }))
        .sort((a, b) => b.total - a.total);
}

function hourlyDaily(rows, getTime, getOutcome) {
    const hourly = {};
    const daily = {};
    for (const row of rows) {
        const t = getTime(row);
        if (!t) continue;
        const d = new Date(t * 1000);
        const h = d.getUTCHours();
        if (!hourly[h]) hourly[h] = { wins: 0, losses: 0 };
        const o = getOutcome(row);
        if (o === 'win') hourly[h].wins++;
        else if (o === 'loss') hourly[h].losses++;
        const dayMs = Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate());
        daily[dayMs] = (daily[dayMs] || 0) + 1;
    }
    const hourlyOut = {};
    for (const h of Object.keys(hourly).sort((a, b) => a - b)) {
        const s = hourly[h];
        hourlyOut[h] = { ...s, total: s.wins + s.losses, win_rate: pct10(s.wins, s.wins + s.losses) };
    }
    const dailyOut = Object.entries(daily).map(([day, count]) => ({ day: parseInt(day, 10), count })).sort((a, b) => a.day - b.day);
    return { hourly: hourlyOut, daily: dailyOut };
}

function matchupTable(rows, getOpponent) {
    const stats = {};
    for (const row of rows) {
        const o = getOpponent(row);
        if (!o) continue;
        if (!stats[o.opponent]) stats[o.opponent] = { opponent: o.opponent, wins: 0, losses: 0 };
        if (o.win) stats[o.opponent].wins++; else stats[o.opponent].losses++;
    }
    const list = Object.values(stats).map((r) => ({ ...r, total: r.wins + r.losses, win_rate: pct10(r.wins, r.wins + r.losses) }));
    return {
        won_against: [...list].sort((a, b) => (b.wins - a.wins) || (b.total - a.total)).slice(0, 10),
        lost_against: [...list].sort((a, b) => (b.losses - a.losses) || (b.total - a.total)).slice(0, 10),
        total_opponents: list.length,
    };
}

router.get('/analytics/maps/:squadron', async (req, res) => {
    const r = range(req.query);
    const body = await cached(`an_maps_${req.params.squadron}_${r.key}`, ANALYTICS_TTL, async () => {
        const rows = await squadronMatches(req.params.squadron, r, 'map_name');
        const stats = {};
        for (const row of rows) {
            const n = normalizeMapName(row.map_name) || { key: 'unknown', display: 'Unknown' };
            if (!stats[n.key]) stats[n.key] = { map_name: n.display, wins: 0, losses: 0 };
            if (row.outcome === 'win') stats[n.key].wins++;
            else if (row.outcome === 'loss') stats[n.key].losses++;
        }
        return winTable(stats);
    });
    send(res, body);
});

router.get('/analytics/time/:squadron', async (req, res) => {
    const r = range(req.query);
    const body = await cached(`an_time_${req.params.squadron}_${r.key}`, ANALYTICS_TTL, async () => {
        const rows = await squadronMatches(req.params.squadron, r, 'endtime_unix');
        return hourlyDaily(rows, (row) => row.endtime_unix, (row) => row.outcome);
    });
    send(res, body);
});

router.get('/analytics/matchup/:squadron', async (req, res) => {
    const r = range(req.query);
    const body = await cached(`an_matchup_${req.params.squadron}_${r.key}`, ANALYTICS_TTL, async () => {
        const rows = await squadronMatches(req.params.squadron, r, 'session_id');
        return matchupTable(rows, (row) => {
            if (!row.winning_sq || !row.losing_sq || row.winning_sq === row.losing_sq || row.outcome === 'unknown') return null;
            return { opponent: row.outcome === 'win' ? row.losing_sq : row.winning_sq, win: row.outcome === 'win' };
        });
    });
    send(res, body);
});

// One row per (player, game) of the squadron, with the match result.
async function squadronPlayerGames(sq, r, columns, group) {
    await squadrons.ensureLoaded();
    const filter = squadrons.resolveFilter(sq);
    const w = pghWhere(filter);
    const rows = await db.all(
        `SELECT ${columns}, m.winning_sq, m.losing_sq, m.winning_clan_id, m.losing_clan_id
         FROM player_games_hist p LEFT JOIN match_summary m ON m.session_id = p.session_id
         WHERE ${w.clause}${r.clause('p.')}${group}`, [...w.params, ...r.params]);
    const variants = new Set(filter.variants);
    return rows.map((row) => ({ ...row, outcome: outcome(row, filter, variants) }));
}

router.get('/analytics/consistency/:squadron', async (req, res) => {
    const r = range(req.query);
    const minGames = parseInt(req.query.min_games, 10) || 10;
    const rows = await cached(`an_cons_${req.params.squadron}_${r.key}`, ANALYTICS_TTL, () => squadronPlayerGames(
        req.params.squadron, r,
        'p.UID, p.nick, p.session_id, SUM(p.ground_kills + p.air_kills) AS total_kills, SUM(p.deaths) AS total_deaths',
        ' GROUP BY p.UID, p.session_id'));
    const byUid = {};
    for (const row of rows) {
        const p = byUid[row.UID] || (byUid[row.UID] = { uid: row.UID, nick: row.nick, games: 0, kills: 0, deaths: 0, wins: 0, losses: 0 });
        p.nick = row.nick;
        p.games++;
        p.kills += row.total_kills || 0;
        p.deaths += row.total_deaths || 0;
        if (row.outcome === 'win') p.wins++;
        else if (row.outcome === 'loss') p.losses++;
    }
    const r2 = (v) => Math.round(v * 100) / 100;
    send(res, Object.values(byUid).filter((p) => p.games >= minGames).map((p) => ({
        uid: p.uid,
        nick: p.nick,
        games: p.games,
        wins: p.wins,
        losses: p.losses,
        avg_kills: r2(p.kills / p.games),
        avg_deaths: r2(p.deaths / p.games),
        kd: r2(p.deaths > 0 ? p.kills / p.deaths : p.kills),
        win_rate: pct10(p.wins, p.wins + p.losses),
    })).sort((a, b) => b.games - a.games));
});

// Shared by squadron comps and the season meta: exact lineups and type
// notation ("3F 4T 1AA") with games and wins.
function addComp(compStats, notationStats, vehicles, display, win, size) {
    const flat = [];
    const types = {};
    for (const [id, n] of vehicles) {
        const t = vehicleType(id);
        types[t] = (types[t] || 0) + n;
        for (let i = 0; i < n; i++) flat.push(id);
    }
    if (flat.length < size) return;
    flat.sort();
    const sig = flat.join('||');
    const notation = compNotation(types);
    let c = compStats.get(sig);
    if (!c) {
        c = {
            vehicles: [...vehicles.entries()].map(([id, count]) => ({
                vehicle_internal: id, vehicle: display(id), type: vehicleType(id), count,
            })).sort((a, b) => a.vehicle.localeCompare(b.vehicle)),
            types, notation, size: flat.length, games: 0, wins: 0, losses: 0,
        };
        compStats.set(sig, c);
    }
    let n = notationStats.get(notation);
    if (!n) { n = { notation, types: { ...types }, size: flat.length, games: 0, wins: 0, losses: 0 }; notationStats.set(notation, n); }
    for (const s of [c, n]) {
        s.games++;
        if (win === true) s.wins++;
        else if (win === false) s.losses++;
    }
}

const withRate = (s) => ({ ...s, win_rate: pct10(s.wins, s.wins + s.losses) });

router.get('/analytics/comps/:squadron', async (req, res) => {
    const r = range(req.query);
    const minSize = Math.max(1, parseInt(req.query.min_size, 10) || 8);
    const body = await cached(`an_comps_${req.params.squadron}_${r.key}_${minSize}`, ANALYTICS_TTL, async () => {
        const rows = await squadronPlayerGames(req.params.squadron, r,
            'p.session_id, p.vehicle, p.vehicle_internal, p.ground_kills, p.air_kills, p.deaths', '');
        const sessionOutcome = new Map();
        const sessionVehicles = new Map();
        const veh = new Map();
        for (const row of rows) {
            if (!row.session_id || !row.vehicle_internal || row.vehicle_internal === 'DISCONNECTED') continue;
            // Case-only duplicates (germ_leopard_I / germ_leopard_i) join.
            const id = row.vehicle_internal.toLowerCase();
            if (!sessionOutcome.has(row.session_id)) sessionOutcome.set(row.session_id, row.outcome);
            const o = sessionOutcome.get(row.session_id);
            let vm = sessionVehicles.get(row.session_id);
            if (!vm) { vm = new Map(); sessionVehicles.set(row.session_id, vm); }
            vm.set(id, (vm.get(id) || 0) + 1);
            let s = veh.get(id);
            if (!s) {
                s = { display: normalizeVehicleName(row.vehicle) || id, spawns: 0, kills: 0, deaths: 0, sessions: new Map() };
                veh.set(id, s);
            }
            s.spawns++;
            s.kills += (row.ground_kills || 0) + (row.air_kills || 0);
            s.deaths += row.deaths || 0;
            if (!s.sessions.has(row.session_id)) s.sessions.set(row.session_id, o);
        }
        const total = sessionOutcome.size;
        const topVehicles = [...veh.entries()].map(([id, s]) => {
            let wins = 0;
            let losses = 0;
            for (const o of s.sessions.values()) { if (o === 'win') wins++; else if (o === 'loss') losses++; }
            return {
                vehicle_internal: id, vehicle: s.display, type: vehicleType(id), spawns: s.spawns,
                sessions: s.sessions.size, share_pct: pct10(s.sessions.size, total), kills: s.kills, deaths: s.deaths,
                kd: s.deaths > 0 ? Math.round((s.kills / s.deaths) * 100) / 100 : s.kills,
                wins, losses, win_rate: pct10(wins, wins + losses),
            };
        }).sort((a, b) => b.spawns - a.spawns).slice(0, 50);
        const compStats = new Map();
        const notationStats = new Map();
        for (const [sid, vm] of sessionVehicles) {
            const o = sessionOutcome.get(sid);
            addComp(compStats, notationStats, vm, (id) => veh.get(id).display, o === 'win' ? true : o === 'loss' ? false : null, minSize);
        }
        return {
            min_size: minSize,
            notations: [...notationStats.values()].map(withRate).sort((a, b) => b.games - a.games),
            total_sessions: total,
            top_vehicles: topVehicles,
            compositions: [...compStats.values()].map(withRate)
                .sort((a, b) => (b.games - a.games) || (b.win_rate - a.win_rate)).slice(0, 500),
        };
    });
    send(res, body);
});

// ─── Season meta (all squadrons, per season and bracket) ────────────────
// A game's bracket is the max BR of the schedule week it ended in. A team is
// (session, winning or losing side), so a vehicle counts once per team per
// game, and a mirror match gives it one win and one loss.
const META_MIN_COMP_SIZE = 8;

function weekBrackets(season) {
    const weeks = (season.weeks || []).slice().sort((a, b) => a.start_ts - b.start_ts);
    return weeks.map((w, i) => ({
        max_br: w.max_br,
        start: w.start_ts,
        // Exclusive, but the last week runs to the season's last second.
        end: i + 1 < weeks.length ? weeks[i + 1].start_ts : season.end + 1,
    }));
}

async function computeMeta(season) {
    const weeks = weekBrackets(season);
    const bracketCase = `CASE ${weeks.map((w) =>
        `WHEN t >= ${Number(w.start)} AND t < ${Number(w.end)} THEN '${String(w.max_br)}'`).join(' ')} END`;
    const cte = `
        WITH r AS (
            SELECT p.session_id AS sid, LOWER(p.vehicle_internal) AS v, p.vehicle AS name, p.UID AS uid,
                   p.ground_kills + p.air_kills AS k, p.deaths AS d, p.endtime_unix AS t,
                   CASE WHEN p.clan_id IS NOT NULL AND m.winning_clan_id IS NOT NULL THEN
                            CASE WHEN p.clan_id = m.winning_clan_id THEN 'W'
                                 WHEN p.clan_id = m.losing_clan_id THEN 'L' END
                        WHEN p.squadron_name = m.winning_sq THEN 'W'
                        WHEN p.squadron_name = m.losing_sq THEN 'L' END AS side
            FROM player_games_hist p JOIN match_summary m ON m.session_id = p.session_id
            WHERE p.endtime_unix >= ? AND p.endtime_unix <= ?
              AND p.vehicle_internal IS NOT NULL AND p.vehicle_internal != 'DISCONNECTED'
        ), rb AS (SELECT *, ${bracketCase} AS bracket FROM r WHERE side IS NOT NULL)`;
    const params = [season.start, season.end];
    const teamRows = await bg.all(`${cte}
        SELECT sid, side, bracket, group_concat(v, ',') AS vs FROM rb WHERE bracket IS NOT NULL GROUP BY sid, side`, params);
    const vehRows = await bg.all(`${cte}
        SELECT bracket, v, MAX(name) AS name, COUNT(*) AS spawns, SUM(k) AS kills, SUM(d) AS deaths, COUNT(DISTINCT uid) AS players
        FROM rb WHERE bracket IS NOT NULL GROUP BY bracket, v
        UNION ALL
        SELECT 'all', v, MAX(name), COUNT(*), SUM(k), SUM(d), COUNT(DISTINCT uid)
        FROM rb WHERE bracket IS NOT NULL GROUP BY v`, params);

    const names = new Map();
    const rowStats = new Map();
    for (const r of vehRows) {
        if (!names.has(r.v)) names.set(r.v, normalizeVehicleName(r.name) || r.v);
        if (!rowStats.has(r.bracket)) rowStats.set(r.bracket, new Map());
        rowStats.get(r.bracket).set(r.v, { spawns: r.spawns, kills: r.kills || 0, deaths: r.deaths || 0, players: r.players });
    }
    const teams = teamRows.map((r) => {
        const vehicles = new Map();
        for (const v of String(r.vs).split(',')) vehicles.set(v, (vehicles.get(v) || 0) + 1);
        return { bracket: r.bracket, sid: r.sid, win: r.side === 'W', vehicles };
    });
    const bracketKeys = [...new Set(weeks.map((w) => String(w.max_br)))];
    const buckets = {};
    for (const b of ['all', ...bracketKeys]) {
        buckets[b] = metaBucket(b === 'all' ? teams : teams.filter((t) => t.bracket === b), rowStats.get(b) || new Map(), names);
    }
    return { brackets: bracketKeys.map((br) => ({ max_br: parseFloat(br), games: buckets[br].total_sessions })), buckets };
}

function metaBucket(teams, rowStats, names) {
    const sessions = new Set();
    const veh = new Map();
    const compStats = new Map();
    const notationStats = new Map();
    for (const t of teams) {
        sessions.add(t.sid);
        for (const id of t.vehicles.keys()) {
            const v = veh.get(id) || { games: 0, wins: 0, losses: 0 };
            v.games++;
            if (t.win) v.wins++; else v.losses++;
            veh.set(id, v);
        }
        addComp(compStats, notationStats, t.vehicles, (id) => names.get(id) || id, t.win, META_MIN_COMP_SIZE);
    }
    const teamGames = teams.length;
    const topVehicles = [...veh.entries()].map(([id, v]) => {
        const s = rowStats.get(id) || { spawns: 0, kills: 0, deaths: 0, players: 0 };
        return {
            vehicle_internal: id, vehicle: names.get(id) || id, type: vehicleType(id), spawns: s.spawns,
            sessions: v.games, players: s.players, share_pct: pct10(v.games, teamGames), kills: s.kills, deaths: s.deaths,
            kd: s.deaths > 0 ? Math.round((s.kills / s.deaths) * 100) / 100 : s.kills,
            wins: v.wins, losses: v.losses, win_rate: pct10(v.wins, v.wins + v.losses),
        };
    }).sort((a, b) => (b.sessions - a.sessions) || (b.spawns - a.spawns)).slice(0, 200);
    return {
        min_size: META_MIN_COMP_SIZE,
        total_sessions: sessions.size,
        total_team_games: teamGames,
        top_vehicles: topVehicles,
        notations: [...notationStats.values()].map(withRate).sort((a, b) => b.games - a.games),
        compositions: [...compStats.values()].map(withRate)
            .sort((a, b) => (b.games - a.games) || (b.win_rate - a.win_rate)).slice(0, 500),
    };
}

// An ended season does not change, so its meta is kept on disk. Change
// META_FILE_VERSION when the meta output changes.
const META_FILE_VERSION = 1;
const metaFile = (name) => path.join(config.CACHE_PATH, 'season_meta', `v${META_FILE_VERSION}_${String(name).replace(/[^\w-]/g, '_')}.json`);

async function storedMeta(name, season) {
    const file = metaFile(name);
    try {
        return JSON.parse(await fs.promises.readFile(file, 'utf-8'));
    } catch (err) {
        if (err.code !== 'ENOENT') log.warn('Season meta file unreadable', { file, error: err.message });
    }
    const data = await computeMeta(season);
    try {
        await fs.promises.mkdir(path.dirname(file), { recursive: true });
        await fs.promises.writeFile(`${file}.tmp`, JSON.stringify(data));
        await fs.promises.rename(`${file}.tmp`, file);
    } catch (err) {
        log.warn('Season meta file not written', { file, error: err.message });
    }
    return data;
}

const seasonDone = (season) => season.end < Math.floor(Date.now() / 1000) - DAY;

function seasonMeta(name, season) {
    if (seasonDone(season)) return cached(`meta_${name}`, 24 * 60 * 60 * 1000, () => storedMeta(name, season));
    return cached(`meta_${name}`, 30 * 60 * 1000, () => computeMeta(season));
}

// Make the disk files for the ended seasons, one season at a time.
async function warmStoredMeta() {
    for (const [name, season] of Object.entries(seasonsUtil.getSeasonDetails())) {
        if (seasonDone(season) && !fs.existsSync(metaFile(name))) await storedMeta(name, season);
    }
}

router.get('/analytics/meta', async (req, res) => {
    const name = String(req.query.season || '');
    const season = seasonsUtil.getSeasonDetails()[name];
    if (!season) return fail(res, 400, 'Unknown season', { errorCode: 'UNKNOWN_SEASON' });
    const br = req.query.br ? String(parseFloat(req.query.br)) : 'all';
    const data = await seasonMeta(name, season);
    const bucket = data.buckets[br];
    if (!bucket) return send(res, { season: name, br, brackets: data.brackets, error: 'Unknown bracket', errorCode: 'UNKNOWN_BRACKET' });
    send(res, { season: name, br, brackets: data.brackets, ...bucket }, { maxAge: 600 });
});

// ─── Player analytics ───────────────────────────────────────────────────
// A player has one row per game (SRE: one vehicle per player).

async function playerGames(uid, r, join = 'JOIN') {
    return db.all(
        `SELECT p.session_id, p.squadron_name AS sq, p.endtime_unix, p.vehicle, p.ground_kills, p.air_kills, p.deaths,
                m.map_name, m.winning_sq, m.losing_sq
         FROM player_games_hist p ${join} match_summary m ON m.session_id = p.session_id
         WHERE p.UID = ?${r.clause('p.')}
         ORDER BY p.endtime_unix`, [String(uid), ...r.params]);
}

const sideOf = (row) => (row.sq && row.winning_sq === row.sq ? 'win' : row.sq && row.losing_sq === row.sq ? 'loss' : 'unknown');

router.get('/analytics/player/maps/:uid', async (req, res) => {
    const rows = await playerGames(req.params.uid, range(req.query));
    const stats = {};
    for (const row of rows) {
        if (!row.sq) continue;
        const n = normalizeMapName(row.map_name) || { key: 'unknown', display: 'Unknown' };
        if (!stats[n.key]) stats[n.key] = { map_name: n.display, wins: 0, losses: 0 };
        const o = sideOf(row);
        if (o === 'win') stats[n.key].wins++; else if (o === 'loss') stats[n.key].losses++;
    }
    send(res, winTable(stats));
});

router.get('/analytics/player/time/:uid', async (req, res) => {
    const rows = (await playerGames(req.params.uid, range(req.query))).filter((row) => row.sq);
    send(res, hourlyDaily(rows, (row) => row.endtime_unix, sideOf));
});

router.get('/analytics/player/timeline/:uid', async (req, res) => {
    const rows = await playerGames(req.params.uid, range(req.query), 'LEFT JOIN');
    send(res, rows.filter((row) => row.endtime_unix).map((row) => ({
        session_id: row.session_id,
        endtime_unix: row.endtime_unix,
        vehicle: row.vehicle || null,
        kills: (row.ground_kills || 0) + (row.air_kills || 0),
        deaths: row.deaths || 0,
        won: row.winning_sq === row.sq ? 1 : (row.losing_sq === row.sq ? 0 : null),
    })));
});

router.get('/analytics/player/matchup/:uid', async (req, res) => {
    const rows = await playerGames(req.params.uid, range(req.query));
    send(res, matchupTable(rows, (row) => {
        if (!row.sq || !row.winning_sq || !row.losing_sq || row.winning_sq === row.losing_sq) return null;
        const o = sideOf(row);
        if (o === 'unknown') return null;
        return { opponent: o === 'win' ? row.losing_sq : row.winning_sq, win: o === 'win' };
    }));
});

router.get('/analytics/player/squadmates/:uid', async (req, res) => {
    const uid = String(req.params.uid);
    const r = range(req.query);
    const limit = Math.max(1, Math.min(parseInt(req.query.limit, 10) || 20, 50));
    const rows = await db.all(
        `WITH mine AS (
             SELECT session_id, squadron_name FROM player_games_hist me
             WHERE me.UID = ? AND me.nick NOT LIKE 'coop/%'${r.clause('me.')}
         )
         SELECT p.UID AS uid, COUNT(DISTINCT p.session_id) AS shared,
                SUM(CASE WHEN m.winning_sq = mine.squadron_name THEN 1 ELSE 0 END) AS wins,
                SUM(CASE WHEN m.losing_sq = mine.squadron_name THEN 1 ELSE 0 END) AS losses
         FROM mine
         JOIN player_games_hist p ON p.session_id = mine.session_id AND p.squadron_name = mine.squadron_name
         LEFT JOIN match_summary m ON m.session_id = p.session_id
         WHERE p.UID != ? AND p.UID != '' AND p.nick NOT LIKE 'coop/%'
         GROUP BY p.UID HAVING shared > 0
         ORDER BY shared DESC, wins DESC, uid ASC LIMIT ?`,
        [uid, ...r.params, uid, limit]);
    await players.ensureLoaded();
    send(res, rows.map((row) => {
        const wins = Number(row.wins) || 0;
        const losses = Number(row.losses) || 0;
        const p = players.profile(row.uid);
        return {
            uid: row.uid,
            nick: (p && p.nick) || row.uid,
            shared: Number(row.shared) || 0,
            wins,
            losses,
            win_rate: pct10(wins, wins + losses),
        };
    }));
});

// ─── Vehicle analytics ──────────────────────────────────────────────────
// Keyed on vehicle_internal, any case, so case duplicates join and country
// variants stay apart. Raw reads use COLLATE NOCASE (idx_pgh_vehicle_internal_nocase);
// pgh_day reads list the stored case forms (idx_pghd_vehicle).

let caseVariants = { at: 0, map: new Map() }; // lower id -> [stored ids]

async function variantsOf(internal) {
    if (Date.now() - caseVariants.at > 10 * 60 * 1000) {
        const src = statsSource({ start: null, end: null }, [{ sql: "vehicle_internal <> ''" }]);
        const rows = await db.all(`SELECT DISTINCT vehicle_internal FROM ${src.sql}`, src.params);
        const map = new Map();
        for (const { vehicle_internal: v } of rows) {
            const k = v.toLowerCase();
            if (!map.has(k)) map.set(k, []);
            map.get(k).push(v);
        }
        caseVariants = { at: Date.now(), map };
    }
    return caseVariants.map.get(String(internal).toLowerCase()) || [String(internal)];
}

async function vehicleWhere(internal) {
    const ids = await variantsOf(internal);
    return [{ sql: `vehicle_internal IN (${placeholders(ids)})`, params: ids }];
}

router.get('/analytics/vehicle-list', async (req, res) => {
    const body = await cached('vehicle_list', 10 * 60 * 1000, async () => {
        const src = statsSource({ start: null, end: null }, [{ sql: "vehicle_internal <> ''" }]);
        const rows = await db.all(
            `SELECT LOWER(vehicle_internal) AS vehicle_internal, SUM(battles) AS total FROM ${src.sql}
             GROUP BY LOWER(vehicle_internal) ORDER BY total DESC`, src.params);
        return { vehicles: rows.filter((r) => r.vehicle_internal !== 'disconnected') };
    });
    send(res, body, { maxAge: 600 });
});

router.get('/analytics/vehicle/stats/:internal', async (req, res) => {
    const r = range(req.query);
    const ids = await variantsOf(req.params.internal);
    const src = statsSource(r.filters, [{ sql: `vehicle_internal IN (${placeholders(ids)})`, params: ids }]);
    // Games (sessions) can hold the vehicle more than once, so they come from raw rows.
    const [row, games] = await Promise.all([
        db.get(`SELECT COUNT(DISTINCT uid) AS players, ${SUMS} FROM ${src.sql}`, src.params),
        db.get(`SELECT COUNT(DISTINCT session_id) AS n FROM player_games_hist
                WHERE vehicle_internal = ? COLLATE NOCASE${r.clause()}`, [ids[0], ...r.params]),
    ]);
    const spawns = row.battles || 0;
    const kills = row.kills || 0;
    const deaths = row.deaths || 0;
    const wins = row.wins || 0;
    send(res, {
        spawns,
        unique_players: row.players || 0,
        sessions: games.n,
        kills,
        deaths,
        kd: deaths > 0 ? Math.round((kills / deaths) * 100) / 100 : kills,
        ks: spawns > 0 ? Math.round((kills / spawns) * 100) / 100 : 0,
        win_rate: pct10(wins, spawns),
        wins,
        losses: spawns - wins,
    });
});

router.get('/analytics/vehicle/players/:internal', async (req, res) => {
    const r = range(req.query);
    const minGames = parseInt(req.query.min_games, 10) || 3;
    const src = statsSource(r.filters, await vehicleWhere(req.params.internal));
    const rows = await db.all(`SELECT uid, ${SUMS} FROM ${src.sql} GROUP BY uid`, src.params);
    await players.ensureLoaded();
    send(res, rows.map((row) => {
        const p = players.profile(row.uid);
        return {
            uid: row.uid,
            nick: p ? p.nick : row.uid,
            squadron: (p && p.squadron_name) || null,
            games: row.battles,
            kills: row.kills,
            deaths: row.deaths,
            kd: row.deaths > 0 ? Math.round((row.kills / row.deaths) * 100) / 100 : row.kills,
            win_rate: pct10(row.wins, row.battles),
            wins: row.wins,
            losses: row.battles - row.wins,
        };
    }).filter((x) => x.games >= minGames).sort((a, b) => b.games - a.games).slice(0, 500));
});

// games = matches the squadron fielded the vehicle in (raw rows, so two
// members in one match count once); wins and losses count player-games.
router.get('/analytics/vehicle/squadrons/:internal', async (req, res) => {
    const r = range(req.query);
    const minGames = parseInt(req.query.min_games, 10) || 3;
    const ids = await variantsOf(req.params.internal);
    const rows = await cached(`an_vsq_${ids.join(',')}_${r.key}`, ANALYTICS_TTL, () => db.all(
        `SELECT squadron_name, COUNT(DISTINCT session_id) AS games, SUM(ground_kills + air_kills) AS kills,
                SUM(deaths) AS deaths, SUM(CASE WHEN UPPER(victor_bool) = 'WIN' THEN 1 ELSE 0 END) AS wins, COUNT(*) AS n
         FROM player_games_hist WHERE vehicle_internal = ? COLLATE NOCASE${r.clause()} AND squadron_name <> ''
         GROUP BY squadron_name`, [ids[0], ...r.params]));
    send(res, rows.map((row) => ({
        squadron: row.squadron_name,
        games: row.games,
        kills: row.kills,
        deaths: row.deaths,
        kd: row.deaths > 0 ? Math.round((row.kills / row.deaths) * 100) / 100 : row.kills,
        win_rate: pct10(row.wins, row.n),
        wins: row.wins,
        losses: row.n - row.wins,
    })).filter((x) => x.games >= minGames).sort((a, b) => b.games - a.games).slice(0, 500));
});

router.get('/analytics/vehicle/maps/:internal', async (req, res) => {
    const r = range(req.query);
    const ids = await variantsOf(req.params.internal);
    const body = await cached(`an_vmaps_${ids.join(',')}_${r.key}`, ANALYTICS_TTL, async () => {
        const rows = await db.all(
            `SELECT p.squadron_name AS sq, m.map_name, m.winning_sq, m.losing_sq
             FROM player_games_hist p JOIN match_summary m ON m.session_id = p.session_id
             WHERE p.vehicle_internal = ? COLLATE NOCASE${r.clause('p.')}
             GROUP BY p.session_id, p.squadron_name`, [ids[0], ...r.params]);
        const stats = {};
        for (const row of rows) {
            if (!row.sq) continue;
            const n = normalizeMapName(row.map_name) || { key: 'unknown', display: 'Unknown' };
            if (!stats[n.key]) stats[n.key] = { map_name: n.display, wins: 0, losses: 0 };
            const o = sideOf(row);
            if (o === 'win') stats[n.key].wins++; else if (o === 'loss') stats[n.key].losses++;
        }
        return winTable(stats);
    });
    send(res, body);
});

module.exports = { router, seasonMeta, warmStoredMeta, variantsOf };
