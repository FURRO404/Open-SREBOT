const { db, bg, cached } = require('../lib/core');
const { parseDateFilters, ttlFor, statsSource, timeClause, placeholders, SUMS, winRate1, kdr1 } = require('../lib/stats');
const { variantsOf } = require('./analytics');
const players = require('../lib/players');
const squadrons = require('../lib/squadrons');
const { send, paging, router: makeRouter } = require('../lib/core');

const router = makeRouter();

// The boards read every row in a range, so they run on the background
// connection: a cold board must not block the short queries on `db`.
// The full sorted list for a range is cached once. limit/offset/sort/order
// and the row filters work on that list, so each page costs no query.
// No `limit` returns every row (old reply); new callers should page.

// keys maps a sort field to a function, for a ratio that the row holds
// only rounded.
function sortRows(rows, query, allowed, defaultSort, keys = {}) {
    const field = allowed.includes(query.sort) ? query.sort : null;
    if (!field) return rows;
    const dir = String(query.order || 'desc').toLowerCase() === 'asc' ? 1 : -1;
    const key = keys[field] || ((r) => r[field]);
    return [...rows].sort((a, b) => {
        const av = key(a);
        const bv = key(b);
        if (typeof av === 'string' || typeof bv === 'string') return dir * String(av || '').localeCompare(String(bv || ''));
        return dir * ((av || 0) - (bv || 0)) || (b[defaultSort] || 0) - (a[defaultSort] || 0);
    });
}

function pageInfo(out, rows, page) {
    if (page.limit == null && !page.offset) return rows;
    const slice = rows.slice(page.offset, page.limit == null ? undefined : page.offset + page.limit);
    Object.assign(out, { limit: page.limit, offset: page.offset, returned: slice.length, truncated: page.offset + slice.length < rows.length });
    return slice;
}

const norm = (s) => String(s || '').replace(/ /g, ' ').toLowerCase().trim();

// ─── Players ────────────────────────────────────────────────────────────

const PLAYER_SORTS = ['total_score', 'total_kills', 'ground_kills', 'air_kills', 'total_battles', 'wins',
    'win_rate', 'kdr', 'kills_per_spawn', 'deaths', 'assists', 'captures', 'nick'];
const PLAYER_SORT_KEYS = {
    kdr: (r) => (r.deaths > 0 ? r.total_kills / r.deaths : r.total_kills),
    win_rate: (r) => (r.total_battles > 0 ? r.wins / r.total_battles : 0),
    kills_per_spawn: (r) => (r.total_battles > 0 ? r.total_kills / r.total_battles : 0),
};

// Rows of each squadron in a cached list, for the squadron pickers. Kept on
// the list, so they are counted once for each range.
function squadronCounts(full, rows, field) {
    if (!full.squadronCounts) {
        const counts = new Map();
        for (const r of rows) if (r[field]) counts.set(r[field], (counts.get(r[field]) || 0) + 1);
        full.squadronCounts = [...counts.entries()].sort((a, b) => b[1] - a[1]).map(([name, count]) => ({ name, count }));
    }
    return full.squadronCounts;
}

async function playersBoard(f) {
    await Promise.all([players.ensureLoaded(), squadrons.ensureLoaded()]);
    const src = statsSource(f);
    const rows = await bg.all(
        `SELECT uid, ${SUMS}, SUM(ground_kills + air_kills + assists * 0.5 + captures * 2) AS score
         FROM ${src.sql} GROUP BY uid HAVING SUM(ground_kills + air_kills) > 0
         ORDER BY score DESC`, src.params);
    return {
        date_filter: f.meta(),
        timeframe: f.hasFilter ? 'filtered' : 'all-time',
        total_players: rows.length,
        players: rows.map((r) => {
            const id = players.displayIdentity(r.uid);
            return {
                uid: r.uid,
                nick: id.nick,
                squadron_name: id.tag_name,
                squadron_short_name: id.short_name,
                squadron_clan_id: id.clan_id,
                total_kills: r.kills,
                ground_kills: r.ground_kills,
                air_kills: r.air_kills,
                total_battles: r.battles,
                wins: r.wins,
                win_rate: winRate1(r.wins, r.battles),
                kdr: kdr1(r.kills, r.deaths),
                deaths: r.deaths,
                assists: r.assists,
                captures: r.captures,
                total_score: Math.round(r.score || 0),
            };
        }),
    };
}

router.get('/leaderboard/players', async (req, res) => {
    const f = parseDateFilters(req.query);
    const page = paging(req.query, null, 10000);
    const full = await cached(`lb_players_${f.key}`, ttlFor(f), () => playersBoard(f));
    const q = norm(req.query.q);
    const sq = norm(req.query.squadron);
    const minBattles = parseInt(req.query.min_battles, 10) || 0;
    // rank is the place in the sorted list before the filters.
    const sorted = sortRows(full.players, req.query, PLAYER_SORTS, 'total_score', PLAYER_SORT_KEYS);
    const rank = new Map();
    let rows = sorted;
    if (q || sq || minBattles) {
        sorted.forEach((r, i) => rank.set(r, i + 1));
        if (q) rows = rows.filter((r) => norm(r.nick).includes(q) || String(r.uid).includes(q));
        if (sq) rows = rows.filter((r) => norm(r.squadron_name) === sq || norm(r.squadron_short_name) === sq);
        if (minBattles) rows = rows.filter((r) => r.total_battles >= minBattles);
    }
    const { squadronCounts: _counts, ...rest } = full;
    const out = { ...rest, total_rows: rows.length };
    if (req.query.include_squadrons) out.squadrons = squadronCounts(full, full.players, 'squadron_name');
    const paged = pageInfo(out, rows, page);
    // A full list (no limit or offset) keeps the old reply, with no rank.
    out.players = page.limit == null && !page.offset
        ? paged
        : paged.map((r, i) => ({ ...r, rank: rank.get(r) || page.offset + i + 1 }));
    send(res, out);
});

// ─── Vehicles ───────────────────────────────────────────────────────────

const VEHICLE_SORTS = ['total_kills', 'ground_kills', 'air_kills', 'battles', 'wins', 'win_rate', 'kdr',
    'deaths', 'assists', 'captures', 'player_nick', 'vehicle'];

// The board has one row for each (player, vehicle) with a kill: about
// 570,000 rows for all time. An object for each row costs seconds and much
// heap, so the rows stay in columns, and a row becomes an object only when
// a page sends it. SQLite packs each row into one string for the same
// reason: one value for each row converts much faster than ten.
const COLS = ['battles', 'wins', 'ground_kills', 'air_kills', 'assists', 'captures', 'deaths'];

async function vehiclesBoard(f, vehicle) {
    await Promise.all([players.ensureLoaded(), squadrons.ensureLoaded()]);
    const where = vehicle ? [{ sql: 'vehicle = ? COLLATE NOCASE', params: [vehicle] }] : [];
    const sql = (src) => bg.all(
        `SELECT uid || '|' || ${COLS.map((c) => `SUM(${c})`).join(" || '|' || ")}
                || '|' || COALESCE(vehicle_internal, '') || '|' || COALESCE(MAX(vehicle), '') AS r
         FROM ${src.sql} GROUP BY uid, vehicle_internal HAVING SUM(ground_kills + air_kills) > 0`, src.params);
    // All time reads the covering index in group order: half the time of
    // the primary key scan. A season range reads fewer rows by day instead.
    let rows;
    if (f.start == null && !vehicle) {
        rows = await sql(statsSource(f, where, { rollupIndex: 'idx_pghd_uv' }))
            .catch(() => sql(statsSource(f, where))); // index not built yet
    } else {
        rows = await sql(statsSource(f, where));
    }

    const n = rows.length;
    const board = {
        date_filter: f.meta(),
        n,
        uid: new Array(n),
        veh: new Int32Array(n),   // index into vehicles
        vehicles: [],             // { internal, name }
        cols: Object.fromEntries(COLS.map((c) => [c, new Int32Array(n)])),
        kills: new Int32Array(n),
        orders: new Map(),
    };
    const uids = new Map();
    const vehs = new Map();
    for (let i = 0; i < n; i += 1) {
        const parts = rows[i].r.split('|');
        let u = uids.get(parts[0]);
        if (u === undefined) { u = parts[0]; uids.set(u, u); }
        board.uid[i] = u;
        for (let c = 0; c < COLS.length; c += 1) board.cols[COLS[c]][i] = Number(parts[c + 1]);
        board.kills[i] = board.cols.ground_kills[i] + board.cols.air_kills[i];
        const internal = parts[COLS.length + 1];
        const name = parts.slice(COLS.length + 2).join('|');
        const key = `${internal}|${name}`;
        let v = vehs.get(key);
        if (v === undefined) { v = board.vehicles.length; vehs.set(key, v); board.vehicles.push({ internal: internal || null, name }); }
        board.veh[i] = v;
    }
    rows = null;
    const order = Array.from({ length: n }, (_, i) => i);
    order.sort((i, j) => (board.kills[j] - board.kills[i]) || (board.cols.battles[j] - board.cols.battles[i]));
    board.orders.set('', Uint32Array.from(order));
    return board;
}

// Sorts start from the default order and the sort is stable, so ties keep
// that order, as they did when the rows were objects.
function sortedOrder(board, compare) {
    return Uint32Array.from(Array.from(board.orders.get('')).sort(compare));
}

// Player names and squadrons for the board's uids, made on first use.
function boardIdentity(board) {
    if (!board.ident) {
        board.ident = new Map();
        for (const u of new Set(board.uid)) board.ident.set(u, players.displayIdentity(u));
    }
    return board.ident;
}

function boardRow(board, i) {
    const id = boardIdentity(board).get(board.uid[i]);
    const v = board.vehicles[board.veh[i]];
    const c = board.cols;
    return {
        vehicle: v.name,
        vehicle_internal: v.internal,
        player_uid: board.uid[i],
        player_nick: id.nick,
        player_squadron_name: id.tag_name,
        player_squadron_short_name: id.short_name,
        player_squadron_clan_id: id.clan_id,
        total_kills: board.kills[i],
        ground_kills: c.ground_kills[i],
        air_kills: c.air_kills[i],
        battles: c.battles[i],
        wins: c.wins[i],
        win_rate: winRate1(c.wins[i], c.battles[i]),
        kdr: kdr1(board.kills[i], c.deaths[i]),
        deaths: c.deaths[i],
        assists: c.assists[i],
        captures: c.captures[i],
    };
}

// The row order for a sort field, cached on the board. Same rules as
// sortRows: ties go by total kills, names compare as text.
function boardOrder(board, query) {
    const field = VEHICLE_SORTS.includes(query.sort) ? query.sort : null;
    if (!field) return board.orders.get('');
    const dir = String(query.order || 'desc').toLowerCase() === 'asc' ? 1 : -1;
    const key = `${field}_${dir}`;
    if (!board.orders.has(key)) {
        const c = board.cols;
        let value;
        if (field === 'player_nick' || field === 'vehicle') {
            // Rank the distinct names once, then sort the rows by rank.
            const ident = boardIdentity(board);
            const nameOf = field === 'vehicle'
                ? (i) => board.vehicles[board.veh[i]].name || ''
                : (i) => ident.get(board.uid[i]).nick || '';
            const names = [...new Set(Array.from({ length: board.n }, (_, i) => nameOf(i)))].sort((a, b) => a.localeCompare(b));
            const rank = new Map(names.map((name, r) => [name, r]));
            const ranks = Int32Array.from({ length: board.n }, (_, i) => rank.get(nameOf(i)));
            value = (i) => ranks[i];
        } else if (field === 'total_kills') value = (i) => board.kills[i];
        else if (field === 'win_rate') value = (i) => winRate1(c.wins[i], c.battles[i]);
        else if (field === 'kdr') value = (i) => kdr1(board.kills[i], c.deaths[i]);
        else value = (i) => c[field][i];
        const text = field === 'player_nick' || field === 'vehicle';
        board.orders.set(key, sortedOrder(board, (i, j) => dir * (value(i) - value(j)) || (text ? 0 : board.kills[j] - board.kills[i])));
    }
    return board.orders.get(key);
}

// The group=vehicle row for one vehicle, with the same rules as
// vehicleTotals: player rows with one kill or more.
async function vehicleTotal(f, internal) {
    const ids = await variantsOf(internal);
    const src = statsSource(f, [{ sql: `vehicle_internal IN (${placeholders(ids)})`, params: ids }]);
    const r = await db.get(
        `SELECT MAX(vehicle) AS vehicle, COUNT(*) AS players, SUM(battles) AS total_battles, SUM(wins) AS total_wins,
                SUM(ground_kills) AS ground_kills, SUM(air_kills) AS air_kills, SUM(kills) AS total_kills, SUM(deaths) AS deaths
         FROM (SELECT uid, MAX(vehicle) AS vehicle, ${SUMS} FROM ${src.sql}
               GROUP BY uid HAVING SUM(ground_kills + air_kills) > 0)`, src.params);
    if (!r || !r.players) return [];
    return [{ vehicle: r.vehicle, vehicle_internal: ids[0], players: r.players, total_battles: r.total_battles,
        total_wins: r.total_wins, ground_kills: r.ground_kills, air_kills: r.air_kills, total_kills: r.total_kills, deaths: r.deaths }];
}

// One row for each vehicle: the sums of its player rows. Kept on the board.
function vehicleTotals(board) {
    if (!board.vehicleTotals) {
        const map = new Map();
        const c = board.cols;
        for (const i of board.orders.get('')) {
            const v = board.vehicles[board.veh[i]];
            const key = norm(v.internal || v.name);
            let t = map.get(key);
            if (!t) {
                t = { vehicle: v.name, vehicle_internal: v.internal, players: 0, total_battles: 0,
                    total_wins: 0, ground_kills: 0, air_kills: 0, total_kills: 0, deaths: 0 };
                map.set(key, t);
            }
            t.players += 1;
            t.total_battles += c.battles[i];
            t.total_wins += c.wins[i];
            t.ground_kills += c.ground_kills[i];
            t.air_kills += c.air_kills[i];
            t.total_kills += board.kills[i];
            t.deaths += c.deaths[i];
        }
        board.vehicleTotals = [...map.values()].sort((a, b) => b.total_battles - a.total_battles);
    }
    return board.vehicleTotals;
}

// group=vehicle gives one row for each vehicle (players with a kill only).
router.get('/leaderboard/vehicles', async (req, res) => {
    const f = parseDateFilters(req.query);
    const vehicle = req.query.vehicle ? String(req.query.vehicle) : null;
    const page = paging(req.query, null, 10000);

    const internal = req.query.vehicle_internal ? norm(req.query.vehicle_internal) : null;
    // One vehicle's totals come from its own rows, not from the full board.
    if (req.query.group === 'vehicle' && internal && !vehicle) {
        const totals = await cached(`lb_vehicle_total_${internal}_${f.key}`, ttlFor(f), () => vehicleTotal(f, internal));
        return send(res, { date_filter: f.meta(), total_rows: totals.length, vehicles: totals });
    }
    const full = await cached(`lb_vehicles_${vehicle || ''}_${f.key}`, ttlFor(f), () => vehiclesBoard(f, vehicle));
    if (req.query.group === 'vehicle') {
        let totals = vehicleTotals(full);
        if (internal) totals = totals.filter((t) => norm(t.vehicle_internal) === internal);
        return send(res, { date_filter: full.date_filter, total_rows: totals.length, vehicles: totals });
    }
    const board = full;
    const term = norm(req.query.search || req.query.q);
    const sq = req.query.squadron ? norm(req.query.squadron) : null;
    const minKills = parseInt(req.query.min_kills, 10) || 0;
    const ident = term || sq ? boardIdentity(board) : null;
    const vehName = (i) => board.vehicles[board.veh[i]].name;
    const tests = [];
    if (internal) tests.push((i) => norm(board.vehicles[board.veh[i]].internal) === internal);
    if (term) tests.push((i) => norm(vehName(i)).includes(term) || norm(ident.get(board.uid[i]).nick).includes(term));
    if (sq) tests.push((i) => norm(ident.get(board.uid[i]).tag_name) === sq);
    if (minKills > 0) tests.push((i) => board.kills[i] >= minKills);
    let rows = boardOrder(board, req.query);
    if (tests.length) rows = rows.filter((i) => tests.every((t) => t(i)));
    // With a search term, vehicle names that start with it come first.
    if (term) {
        const starts = (i) => norm(vehName(i)).startsWith(term);
        rows = [...rows.filter(starts), ...rows.filter((i) => !starts(i))];
    }

    const out = { date_filter: board.date_filter, total_rows: rows.length, filtered: tests.length > 0 };
    // The squadron picker counts the unfiltered list.
    if (req.query.include_squadrons) {
        if (!board.squadronCounts) {
            const id = boardIdentity(board);
            const counts = new Map();
            for (const i of board.orders.get('')) {
                const name = id.get(board.uid[i]).tag_name;
                if (name) counts.set(name, (counts.get(name) || 0) + 1);
            }
            board.squadronCounts = [...counts.entries()].sort((a, b) => b[1] - a[1]).map(([name, count]) => ({ name, count }));
        }
        out.squadrons = board.squadronCounts;
    }
    out.vehicles = Array.from(pageInfo(out, rows, page), (i) => boardRow(board, i));
    send(res, out);
});

// ─── Squadrons ──────────────────────────────────────────────────────────

async function squadronsBoard(f) {
    await squadrons.ensureLoaded();
    const src = statsSource(f, [{ sql: "squadron_name IS NOT NULL AND squadron_name <> 'UNKNOWN'" }]);
    // Battles and wins are matches, as on the squadron page. The player rows
    // give one battle for each member in a match.
    const t = timeClause(f);
    const matchSides = (win, lose) => bg.all(
        `SELECT side, COUNT(*) AS battles, SUM(won) AS wins FROM (
            SELECT ${win} AS side, 1 AS won FROM match_summary WHERE ${win} IS NOT NULL${t.clause}
            UNION ALL
            SELECT ${lose}, 0 FROM match_summary WHERE ${lose} IS NOT NULL AND ${lose} IS NOT ${win}${t.clause}
         ) GROUP BY side`, [...t.params, ...t.params]);
    const [rows, clanMatches, nameMatches, matchTotal] = await Promise.all([
        bg.all(
            `SELECT clan_id, squadron_name, ${SUMS} FROM ${src.sql}
             GROUP BY clan_id, squadron_name HAVING SUM(ground_kills + air_kills) > 0`, src.params),
        matchSides('winning_clan_id', 'losing_clan_id'),
        matchSides('winning_sq', 'losing_sq'),
        bg.get(`SELECT COUNT(*) AS n FROM match_summary WHERE 1 = 1${t.clause}`, t.params),
    ]);
    const byClan = new Map(clanMatches.map((r) => [Number(r.side), r]));
    const byName = new Map(nameMatches.map((r) => [r.side, r]));
    const points = new Map(squadrons.allRows().map((r) => [r.long_name, r.clanrating || 0]));
    const groups = new Map();
    for (const r of rows) {
        // clan_id first, so renamed squadrons join their current row.
        const hit = squadrons.clanRow(r.clan_id || null) || squadrons.find(r.squadron_name);
        const longName = hit ? hit.long_name : r.squadron_name;
        const key = hit && hit.clan_id != null ? `cid_${hit.clan_id}` : `name_${longName}`;
        let g = groups.get(key);
        if (!g) {
            g = {
                clan_id: hit ? hit.clan_id : null,
                tag_name: hit ? hit.tag_name : r.squadron_name,
                short_name: hit ? hit.short_name : null,
                long_name: longName,
                player_count: hit ? hit.members || 0 : 0,
                total_kills: 0, ground_kills: 0, air_kills: 0, total_battles: 0, wins: 0, deaths: 0, assists: 0, captures: 0,
                names: new Set(),
            };
            const m = g.clan_id != null ? byClan.get(Number(g.clan_id)) : null;
            if (m) { g.total_battles = m.battles; g.wins = m.wins; }
            groups.set(key, g);
        }
        // A squadron with no clan_id counts the matches of each of its names.
        if (g.clan_id == null && !g.names.has(r.squadron_name)) {
            g.names.add(r.squadron_name);
            const m = byName.get(r.squadron_name);
            if (m) { g.total_battles += m.battles; g.wins += m.wins; }
        }
        g.total_kills += r.kills;
        g.ground_kills += r.ground_kills;
        g.air_kills += r.air_kills;
        g.deaths += r.deaths;
        g.assists += r.assists;
        g.captures += r.captures;
    }
    const list = [...groups.values()].map((g) => {
        const total = points.get(g.long_name) || 0;
        return {
            ...g,
            win_rate: winRate1(g.wins, g.total_battles),
            kdr: kdr1(g.total_kills, g.deaths),
            points: { total_points: total, has_points_data: total > 0 },
        };
    });
    // Squadrons with points first, by points; then by kills.
    list.sort((a, b) => {
        const ap = a.points.has_points_data;
        const bp = b.points.has_points_data;
        if (ap && bp) return b.points.total_points - a.points.total_points;
        if (ap !== bp) return ap ? -1 : 1;
        return b.total_kills - a.total_kills;
    });
    // Same key order as the old reply.
    const ordered = list.map((s) => ({
        clan_id: s.clan_id, tag_name: s.tag_name, short_name: s.short_name, long_name: s.long_name,
        player_count: s.player_count, total_kills: s.total_kills, ground_kills: s.ground_kills,
        air_kills: s.air_kills, total_battles: s.total_battles, wins: s.wins, win_rate: s.win_rate,
        kdr: s.kdr, deaths: s.deaths, assists: s.assists, captures: s.captures, points: s.points,
    }));
    return {
        date_filter: f.meta(),
        timeframe: f.hasFilter ? 'filtered' : 'all-time',
        total_squadrons: ordered.length,
        total_matches: (matchTotal && matchTotal.n) || 0,
        squadrons: ordered,
    };
}

router.get('/leaderboard/squadrons', async (req, res) => {
    const f = parseDateFilters(req.query);
    const page = paging(req.query, null, 10000);
    const full = await cached(`lb_squadrons_${f.key}`, ttlFor(f), () => squadronsBoard(f));
    const q = norm(req.query.q);
    let rows = full.squadrons;
    if (q) rows = rows.filter((s) => [s.tag_name, s.short_name, s.long_name].some((n) => norm(n).includes(q)));
    rows = sortRows(rows, req.query, ['total_kills', 'total_battles', 'wins', 'win_rate', 'kdr', 'player_count', 'deaths'], 'total_kills');
    const out = { ...full };
    out.squadrons = pageInfo(out, rows, page);
    if (q) out.total_rows = rows.length;
    send(res, out);
});

// ─── Global stats ───────────────────────────────────────────────────────

router.get('/leaderboard/stats', async (req, res) => {
    const f = parseDateFilters(req.query);
    send(res, await cached(`lb_stats_${f.key}`, ttlFor(f, 10 * 60 * 1000), () => statsBody(f)));
});

async function statsBody(f) {
    const src = statsSource(f);
    const t = timeClause(f);
    const [totals, top, matches] = await Promise.all([
        bg.get(`SELECT COUNT(DISTINCT uid) AS total_players, COUNT(DISTINCT vehicle) AS total_vehicles_used,
                       SUM(battles) AS total_battles FROM ${src.sql}`, src.params),
        bg.all(`SELECT vehicle, MAX(NULLIF(vehicle_internal, '')) AS vehicle_internal, SUM(battles) AS usage_count
                FROM ${src.sql} GROUP BY vehicle ORDER BY usage_count DESC LIMIT 12`, src.params),
        bg.get(`SELECT COUNT(*) AS n FROM match_summary WHERE 1 = 1${t.clause}`, t.params),
    ]);
    return {
        date_filter: f.meta(),
        total_players: totals.total_players,
        total_vehicles_used: totals.total_vehicles_used,
        // total_battles is player-games; total_matches is matches.
        total_battles: totals.total_battles || 0,
        total_matches: (matches && matches.n) || 0,
        last_updated: new Date().toISOString(),
        top_vehicles: top.map((r) => ({ vehicle: r.vehicle, vehicle_internal: r.vehicle_internal || null, usage_count: r.usage_count })),
    };
}

// Fill the all-time boards with the route cache keys, so the first visitor
// after a start does not pay for them. One at a time: they share the disk.
async function warm() {
    const f = parseDateFilters({});
    await cached(`lb_stats_${f.key}`, ttlFor(f, 10 * 60 * 1000), () => statsBody(f));
    await cached(`lb_players_${f.key}`, ttlFor(f), () => playersBoard(f));
    await cached(`lb_squadrons_${f.key}`, ttlFor(f), () => squadronsBoard(f));
    await cached(`lb_vehicles__${f.key}`, ttlFor(f), () => vehiclesBoard(f, null));
}

module.exports = { router, warm };
