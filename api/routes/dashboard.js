// The signed-in player's dashboard: one reply with everything the page
// draws, built from the player's own rows and cached per player.
const zlib = require('zlib');
const { db, squadronsDb, pointsDb, cached, log } = require('../lib/core');
const { DAY, placeholders, pct10 } = require('../lib/stats');
const players = require('../lib/players');
const squadrons = require('../lib/squadrons');
const { normalizeMapName } = require('../lib/matches');
const { normalizeVehicleName } = require('../lib/vehicles');
const { send, fail, router: makeRouter } = require('../lib/core');

const router = makeRouter();
const DASHBOARD_TTL = 2 * 60 * 1000;

// A session is a run of games with no gap longer than this.
const SESSION_GAP = 90 * 60;
// Stacks are found in the newest games only, to bound the teammate read.
const STACK_GAMES = 1500;
// A game counts for a stack when at least this many of the player's
// squadmates in it belong to the stack (5 of the 8 with the player).
const STACK_MIN_PRESENT = 4;
// Mates join a stack while their average game overlap (Jaccard) with the
// members so far is above this. Tuned on squadrons that run several
// lineups at once and on players who move between squadrons.
const STACK_JOIN = 0.22;
const STACK_MAX_MEMBERS = 11;
// A member is listed when they were in at least this share of its games.
const STACK_MEMBER_SHARE = 0.25;
const IN_CHUNK = 500;

const num = (v) => Number(v) || 0;
const kd2 = (k, d) => Math.round((d > 0 ? k / d : k) * 100) / 100;
const per2 = (k, n) => (n > 0 ? Math.round((k / n) * 100) / 100 : 0);

function gunzipJson(data) {
    if (data == null) return null;
    try {
        const buf = Buffer.isBuffer(data) ? data : Buffer.from(String(data), 'binary');
        return JSON.parse(zlib.gunzipSync(buf).toString('utf8'));
    } catch {
        try { return JSON.parse(String(data)); } catch { return null; }
    }
}

// Every game of the player, oldest first, with the map.
async function loadGames(uid) {
    const rows = await db.all(
        `SELECT p.session_id, p.squadron_name, p.clan_id, p.vehicle, p.vehicle_internal,
                p.ground_kills + p.air_kills AS kills, p.deaths, p.assists, p.captures,
                UPPER(p.victor_bool) = 'WIN' AS win, p.endtime_unix, m.map_name
         FROM player_games_hist p LEFT JOIN match_summary m ON m.session_id = p.session_id
         WHERE p.UID = ? AND p.nick NOT LIKE 'coop/%' AND p.endtime_unix > 0
         ORDER BY p.endtime_unix, p.session_id`, [uid]);
    return rows.map((r) => ({
        id: r.session_id,
        sq: r.squadron_name,
        clan: r.clan_id != null ? Number(r.clan_id) : null,
        vehicle: normalizeVehicleName(r.vehicle) || r.vehicle_internal || '',
        vi: r.vehicle_internal || '',
        k: num(r.kills),
        d: num(r.deaths),
        a: num(r.assists),
        c: num(r.captures),
        w: r.win ? 1 : 0,
        t: num(r.endtime_unix),
        map: r.map_name,
    }));
}

// Clan points after each game, from the per-game points cache.
async function loadPoints(uid, games) {
    const out = new Map(); // session_id -> { after, diff }
    const byId = new Map(games.map((g) => [g.id, g]));
    const ids = [...byId.keys()];
    for (let i = 0; i < ids.length; i += IN_CHUNK) {
        const chunk = ids.slice(i, i + IN_CHUNK);
        const rows = await pointsDb.all(
            `SELECT game_id, clan_id, diffs_json, updated_json FROM game_cache WHERE game_id IN (${placeholders(chunk)})`,
            chunk).catch((err) => {
            log.warn('Dashboard points read failed', { error: err.message });
            return [];
        });
        for (const row of rows) {
            const game = byId.get(row.game_id);
            if (game && game.clan != null && row.clan_id != null && Number(row.clan_id) !== game.clan) continue;
            const updated = gunzipJson(row.updated_json);
            if (!updated || updated[uid] == null) continue;
            const diffs = gunzipJson(row.diffs_json) || {};
            out.set(row.game_id, { after: num(updated[uid]), diff: num(diffs[uid]) });
        }
    }
    return out;
}

// One row per game day: games, wins, kills, deaths, clan points at the end of the day.
function dailySeries(games, points) {
    const days = new Map();
    for (const g of games) {
        const day = Math.floor(g.t / DAY);
        let row = days.get(day);
        if (!row) { row = [day, 0, 0, 0, 0, null]; days.set(day, row); }
        row[1] += 1; row[2] += g.w; row[3] += g.k; row[4] += g.d;
        const p = points.get(g.id);
        if (p) row[5] = p.after;
    }
    return [...days.values()];
}

function sessionsOf(games) {
    const out = [];
    let cur = null;
    for (const g of games) {
        if (!cur || g.t - cur.end > SESSION_GAP) {
            cur = { start: g.t, end: g.t, games: [] };
            out.push(cur);
        }
        cur.games.push(g);
        cur.end = g.t;
    }
    return out;
}

function summarizeSession(s, points) {
    let wins = 0; let kills = 0; let deaths = 0; let cp = 0; let cpKnown = false;
    const vehicles = new Map();
    const maps = new Map();
    let best = null;
    for (const g of s.games) {
        wins += g.w; kills += g.k; deaths += g.d;
        const p = points.get(g.id);
        if (p) { cp += p.diff; cpKnown = true; }
        const v = vehicles.get(g.vehicle) || { vehicle: g.vehicle, games: 0, kills: 0 };
        v.games += 1; v.kills += g.k;
        vehicles.set(g.vehicle, v);
        const m = normalizeMapName(g.map);
        if (m) maps.set(m.display, (maps.get(m.display) || 0) + 1);
        if (!best || g.k > best.kills) best = { session_id: g.id, kills: g.k, vehicle: g.vehicle, map: m ? m.display : null, win: !!g.w };
    }
    const n = s.games.length;
    return {
        start: s.start,
        end: s.end,
        games: n,
        wins,
        losses: n - wins,
        win_rate: pct10(wins, n),
        kills,
        deaths,
        kd: kd2(kills, deaths),
        kps: per2(kills, n),
        cp_change: cpKnown ? cp : null,
        results: s.games.map((g) => g.w),
        vehicles: [...vehicles.values()].sort((a, b) => b.games - a.games).slice(0, 6),
        maps: [...maps.entries()].sort((a, b) => b[1] - a[1]).slice(0, 4).map(([map, games]) => ({ map, games })),
        best_game: best && best.kills > 0 ? best : null,
    };
}

function vehicleTable(games) {
    const map = new Map();
    for (const g of games) {
        const key = g.vi || g.vehicle;
        if (!key) continue;
        let v = map.get(key);
        if (!v) { v = { vehicle: g.vehicle, vehicle_internal: g.vi || null, games: 0, wins: 0, kills: 0, deaths: 0, last: 0 }; map.set(key, v); }
        v.games += 1; v.wins += g.w; v.kills += g.k; v.deaths += g.d;
        if (g.t >= v.last) { v.last = g.t; v.vehicle = g.vehicle || v.vehicle; }
    }
    return [...map.values()]
        .sort((a, b) => (b.games - a.games) || (b.last - a.last))
        .slice(0, 12)
        .map((v) => ({ ...v, kd: kd2(v.kills, v.deaths), kps: per2(v.kills, v.games), win_rate: pct10(v.wins, v.games) }));
}

function mapTable(games) {
    const map = new Map();
    for (const g of games) {
        const m = normalizeMapName(g.map);
        if (!m) continue;
        const row = map.get(m.key) || { map: m.display, games: 0, wins: 0, kills: 0, deaths: 0 };
        row.games += 1; row.wins += g.w; row.kills += g.k; row.deaths += g.d;
        map.set(m.key, row);
    }
    const rows = [...map.values()].map((r) => ({ map: r.map, games: r.games, win_rate: pct10(r.wins, r.games), kd: kd2(r.kills, r.deaths) }));
    const minGames = Math.max(3, Math.round(games.length * 0.02));
    const ranked = rows.filter((r) => r.games >= minGames);
    const byRate = [...ranked].sort((a, b) => (b.win_rate - a.win_rate) || (b.games - a.games));
    return {
        min_games: minGames,
        best: byRate.slice(0, 3),
        worst: byRate.length > 3 ? byRate.slice(-3).reverse() : [],
        list: ranked.sort((a, b) => (b.games - a.games) || a.map.localeCompare(b.map)).slice(0, 8),
    };
}

function streaks(games) {
    let bestWin = 0; let bestLoss = 0; let run = 0; let runWin = null;
    for (const g of games) {
        if (runWin === !!g.w) run += 1; else { run = 1; runWin = !!g.w; }
        if (runWin) bestWin = Math.max(bestWin, run); else bestLoss = Math.max(bestLoss, run);
    }
    // Days in a row with at least one game (UTC days). A streak stays alive until the end of the day after the last game.
    const days = [...new Set(games.map((g) => Math.floor(g.t / DAY)))].sort((a, b) => a - b);
    let bestDays = 0; let dayRun = 0;
    days.forEach((d, i) => {
        dayRun = i > 0 && d === days[i - 1] + 1 ? dayRun + 1 : 1;
        bestDays = Math.max(bestDays, dayRun);
    });
    const today = Math.floor(Date.now() / 1000 / DAY);
    const alive = days.length > 0 && days[days.length - 1] >= today - 1;
    return {
        current: runWin == null ? 0 : (runWin ? run : -run), best_win: bestWin, worst_loss: bestLoss,
        day_streak: alive ? dayRun : 0, best_day_streak: bestDays,
    };
}

// Games and wins by UTC hour and UTC weekday (0 = Sunday).
function activity(games) {
    const hours = Array.from({ length: 24 }, () => [0, 0]);
    const weekdays = Array.from({ length: 7 }, () => [0, 0]);
    for (const g of games) {
        const d = new Date(g.t * 1000);
        hours[d.getUTCHours()][0] += 1; hours[d.getUTCHours()][1] += g.w;
        weekdays[d.getUTCDay()][0] += 1; weekdays[d.getUTCDay()][1] += g.w;
    }
    return { hours, weekdays };
}

function personalBests(games, sessions, daily) {
    let mostKills = null;
    for (const g of games) {
        if (!mostKills || g.k > mostKills.kills || (g.k === mostKills.kills && g.t > mostKills.t)) {
            mostKills = { session_id: g.id, kills: g.k, deaths: g.d, vehicle: g.vehicle, map: (normalizeMapName(g.map) || {}).display || null, win: !!g.w, t: g.t };
        }
    }
    let bestDay = null;
    for (const [day, n, w, k] of daily) {
        if (n >= 3 && (!bestDay || w > bestDay.wins || (w === bestDay.wins && k > bestDay.kills))) bestDay = { day, games: n, wins: w, kills: k };
    }
    let bestSession = null;
    for (const s of sessions) {
        if (s.games.length < 5) continue;
        let k = 0; let d = 0;
        for (const g of s.games) { k += g.k; d += g.d; }
        const kd = kd2(k, d);
        if (!bestSession || kd > bestSession.kd) bestSession = { start: s.start, games: s.games.length, kills: k, deaths: d, kd };
    }
    const longest = sessions.reduce((a, s) => (!a || s.games.length > a.games ? { start: s.start, games: s.games.length } : a), null);
    return {
        most_kills: mostKills && mostKills.kills > 0 ? mostKills : null,
        best_day: bestDay,
        best_session_kd: bestSession,
        longest_session: longest,
    };
}

// ─── Stacks ─────────────────────────────────────────────────────────────
// A stack is a group of players who keep showing up in the player's
// squad together. Mates are clustered by how much their games with the
// player overlap; each game then goes to the stack with the most of its
// squadmates, when that is at least STACK_MIN_PRESENT of them.

async function stacks(uid, games, nick) {
    const recent = games.slice(-STACK_GAMES);
    if (recent.length < 10) return { games_considered: recent.length, stacks: [] };
    const since = recent[0].t;
    const rows = await db.all(
        `SELECT p.session_id, p.UID AS uid, p.ground_kills + p.air_kills AS kills, p.deaths
         FROM (SELECT session_id, squadron_name FROM player_games_hist
               WHERE UID = ? AND endtime_unix >= ?) me
         JOIN player_games_hist p ON p.session_id = me.session_id AND p.squadron_name = me.squadron_name
         WHERE p.UID != ? AND p.nick NOT LIKE 'coop/%'`, [uid, since, uid]);
    const mates = new Map(); // session -> Set(uid)
    const byMate = new Map(); // uid -> Set(session)
    const mateStat = new Map(); // `${session}|${uid}` -> { k, d }
    for (const r of rows) {
        let s = mates.get(r.session_id);
        if (!s) { s = new Set(); mates.set(r.session_id, s); }
        s.add(r.uid);
        const ms = `${r.session_id}|${r.uid}`;
        const st = mateStat.get(ms);
        if (st) { st.k += r.kills; st.d += r.deaths; } else mateStat.set(ms, { k: r.kills, d: r.deaths });
        let m = byMate.get(r.uid);
        if (!m) { m = new Set(); byMate.set(r.uid, m); }
        m.add(r.session_id);
    }
    const total = recent.length;
    const minCount = Math.max(3, total * 0.03);
    const candidates = [...byMate.keys()]
        .filter((u) => byMate.get(u).size >= minCount)
        .sort((a, b) => byMate.get(b).size - byMate.get(a).size)
        .slice(0, 40);
    const jac = new Map();
    const overlap = (a, b) => {
        const key = a < b ? `${a}|${b}` : `${b}|${a}`;
        let v = jac.get(key);
        if (v === undefined) {
            const A = byMate.get(a); const B = byMate.get(b);
            let i = 0;
            for (const s of (A.size < B.size ? A : B)) if ((A.size < B.size ? B : A).has(s)) i += 1;
            v = i / (A.size + B.size - i);
            jac.set(key, v);
        }
        return v;
    };
    const left = [...candidates];
    const clusters = [];
    while (left.length && clusters.length < 5) {
        const cluster = [left.shift()];
        while (cluster.length < STACK_MAX_MEMBERS) {
            let best = -1; let bestVal = STACK_JOIN;
            left.forEach((m, i) => {
                const v = cluster.reduce((sum, x) => sum + overlap(m, x), 0) / cluster.length;
                if (v > bestVal) { best = i; bestVal = v; }
            });
            if (best < 0) break;
            cluster.push(left.splice(best, 1)[0]);
        }
        if (cluster.length >= STACK_MIN_PRESENT) clusters.push(cluster);
    }
    const clusterSets = clusters.map((c) => new Set(c));
    const assigned = clusters.map(() => []);
    const gameById = new Map(recent.map((g) => [g.id, g]));
    for (const [sid, set] of mates) {
        if (!gameById.has(sid)) continue;
        let bestIdx = -1; let bestN = 0;
        clusterSets.forEach((cs, i) => {
            let n = 0;
            for (const u of set) if (cs.has(u)) n += 1;
            if (n > bestN) { bestN = n; bestIdx = i; }
        });
        if (bestIdx >= 0 && bestN >= STACK_MIN_PRESENT) assigned[bestIdx].push(gameById.get(sid));
    }
    await players.ensureLoaded();
    const out = [];
    clusters.forEach((cluster, i) => {
        const list = assigned[i];
        if (list.length < Math.max(5, total * 0.03)) return;
        let wins = 0; let kills = 0; let deaths = 0; let last = 0;
        for (const g of list) { wins += g.w; kills += g.k; deaths += g.d; last = Math.max(last, g.t); }
        const members = cluster.map((u) => {
            let n = 0; let w = 0; let k = 0; let d = 0;
            for (const g of list) {
                if (!mates.get(g.id).has(u)) continue;
                const st = mateStat.get(`${g.id}|${u}`);
                n += 1; w += g.w; k += st.k; d += st.d;
            }
            const p = players.displayIdentity(u);
            return {
                uid: u, nick: p.nick || u, games: n, share: Math.round((n / list.length) * 100),
                win_rate: pct10(w, n), kd: kd2(k, d), kps: per2(k, n),
            };
        }).filter((m) => m.games / list.length >= STACK_MEMBER_SHARE)
            .sort((a, b) => b.games - a.games)
            .slice(0, 7);
        // The player is part of the stack: 7 mates + you = a full 8.
        members.unshift({
            uid, nick: nick || uid, me: true, games: list.length, share: 100,
            win_rate: pct10(wins, list.length), kd: kd2(kills, deaths), kps: per2(kills, list.length),
        });
        out.push({
            games: list.length,
            wins,
            losses: list.length - wins,
            win_rate: pct10(wins, list.length),
            kd: kd2(kills, deaths),
            kps: per2(kills, list.length),
            share: Math.round((list.length / total) * 100),
            last_played: last,
            members,
        });
    });
    out.sort((a, b) => b.games - a.games);
    return { games_considered: total, stacks: out.slice(0, 3) };
}

// ─── Squadron ───────────────────────────────────────────────────────────

async function squadronCard(uid, identity, games) {
    const clanId = identity.squadron_clan_id;
    if (clanId == null) return null;
    await squadrons.ensureLoaded();
    const since = Math.floor(Date.now() / 1000) - 30 * DAY;
    const [info, members, record] = await Promise.all([
        squadronsDb.get(
            `SELECT clan_id, long_name, short_name, tag_name, position, members, clanrating, wins, battles
             FROM squadrons_data WHERE clan_id = ?`, [clanId]),
        squadronsDb.all('SELECT uid, points FROM squadron_members WHERE clan_id = ? ORDER BY points DESC', [clanId]),
        db.get(
            `SELECT SUM(winning_clan_id = ?) AS wins, SUM(losing_clan_id = ?) AS losses FROM match_summary
             WHERE (winning_clan_id = ? OR losing_clan_id = ?) AND endtime_unix >= ?`,
            [clanId, clanId, clanId, clanId, since]),
    ]);
    if (!info) return null;
    const idx = members.findIndex((m) => String(m.uid) === uid);
    const myRecent = games.filter((g) => g.clan === clanId && g.t >= since);
    const myWins = myRecent.reduce((s, g) => s + g.w, 0);
    const sqWins = num(record && record.wins);
    const sqLosses = num(record && record.losses);
    return {
        clan_id: Number(info.clan_id),
        tag: info.tag_name || info.short_name,
        short_name: info.short_name,
        long_name: info.long_name,
        position: info.position != null ? Number(info.position) : null,
        rating: info.clanrating != null ? Number(info.clanrating) : null,
        members: members.length || num(info.members),
        my_points: idx >= 0 ? num(members[idx].points) : null,
        my_rank: idx >= 0 ? idx + 1 : null,
        last30: {
            games: sqWins + sqLosses,
            wins: sqWins,
            win_rate: pct10(sqWins, sqWins + sqLosses),
            my_games: myRecent.length,
            my_win_rate: pct10(myWins, myRecent.length),
            my_share: sqWins + sqLosses > 0 ? Math.min(100, Math.round((myRecent.length / (sqWins + sqLosses)) * 1000) / 10) : 0,
        },
    };
}

async function buildDashboard(uid) {
    await players.ensureLoaded();
    const last = await players.lastGame(uid);
    if (!last) return null;
    const [games, history] = await Promise.all([loadGames(uid), players.squadronHistory([uid])]);
    const identity = players.buildIdentity(uid, last, history.get(uid));
    const [points, stackData, squadron] = await Promise.all([
        loadPoints(uid, games),
        stacks(uid, games, identity.nick),
        squadronCard(uid, identity, games),
    ]);
    const daily = dailySeries(games, points);
    const sessions = sessionsOf(games);
    let wins = 0; let kills = 0; let deaths = 0;
    for (const g of games) { wins += g.w; kills += g.k; deaths += g.d; }
    return {
        uid,
        nick: identity.nick,
        squadron_name: identity.squadron_name,
        generated_at: Math.floor(Date.now() / 1000),
        first_game: games.length ? games[0].t : null,
        last_game: games.length ? games[games.length - 1].t : null,
        totals: {
            games: games.length, wins, kills, deaths,
            win_rate: pct10(wins, games.length), kd: kd2(kills, deaths), kps: per2(kills, games.length),
            sessions: sessions.length,
        },
        // [day, games, wins, kills, deaths, clan points at end of day or null]
        daily,
        session: sessions.length ? summarizeSession(sessions[sessions.length - 1], points) : null,
        stacks: stackData,
        vehicles: vehicleTable(games),
        maps: mapTable(games),
        streaks: streaks(games),
        activity: activity(games),
        bests: personalBests(games, sessions, daily),
        squadron,
    };
}

router.get('/player/:uid/dashboard', async (req, res) => {
    const uid = String(req.params.uid || '');
    if (!/^\d+$/.test(uid)) return fail(res, 400, 'UID must be numeric');
    const body = await cached(`dashboard_${uid}`, DASHBOARD_TTL, () => buildDashboard(uid));
    if (!body) return fail(res, 404, 'Player not found', { uid });
    // Per-player data: the web server decides who may see it.
    res.set('Cache-Control', 'private, max-age=60');
    send(res, body);
});

module.exports = router;
