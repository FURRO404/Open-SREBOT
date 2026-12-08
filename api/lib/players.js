// Player names in memory: the latest nick and squadron per player, and every
// nick a player used (for search and rename history). Built from the summary
// tables (player_profile, player_nicks) plus raw rows after the last built day.
const { db, log } = require('./core');
const { DAY, rollupState, statsSource } = require('./stats');
const squadrons = require('./squadrons');

const FULL_RELOAD_MS = 5 * 60 * 1000;
const TAIL_RELOAD_MS = 60 * 1000;

let profiles = new Map();   // uid -> { nick, squadron_name, clan_id, endtime_unix }
let nicksByUid = new Map(); // uid -> [{ nick, last_seen }]
let searchRows = [];        // [{ uid, nick, lower, last_seen }]
let fullAt = 0;
let tailAt = 0;
let loading = null;

function addNick(map, uid, nick, lastSeen) {
    let list = map.get(uid);
    if (!list) { list = []; map.set(uid, list); }
    const hit = list.find((n) => n.nick === nick);
    if (hit) hit.last_seen = Math.max(hit.last_seen, lastSeen);
    else list.push({ nick, last_seen: lastSeen });
}

function addProfile(map, row) {
    const prev = map.get(row.uid);
    if (prev && prev.endtime_unix > row.endtime_unix) return;
    map.set(row.uid, {
        nick: row.nick,
        squadron_name: row.squadron_name,
        clan_id: row.clan_id != null ? Number(row.clan_id) : null,
        endtime_unix: Number(row.endtime_unix),
    });
}

function rebuildSearchRows(map) {
    const rows = [];
    for (const [uid, list] of map) {
        for (const n of list) rows.push({ uid, nick: n.nick, lower: n.nick.toLowerCase(), last_seen: n.last_seen });
    }
    return rows;
}

async function load(full) {
    const tailStart = (rollupState().built_to_day + 1) * DAY;
    let nextProfiles = profiles;
    let nextNicks = nicksByUid;
    if (full) {
        const [profileRows, nickRows] = await Promise.all([
            db.all(`SELECT uid, nick, squadron_name, clan_id, last_seen AS endtime_unix FROM player_profile`)
                .catch(() => []),
            db.all(`SELECT uid, nick, last_seen FROM player_nicks`).catch(() => []),
        ]);
        nextProfiles = new Map();
        for (const r of profileRows) addProfile(nextProfiles, r);
        nextNicks = new Map();
        for (const r of nickRows) addNick(nextNicks, r.uid, r.nick, Number(r.last_seen));
    } else {
        nextProfiles = new Map(profiles);
        nextNicks = new Map([...nicksByUid].map(([k, v]) => [k, v.map((n) => ({ ...n }))]));
    }
    // Raw rows after the last built day. Bare columns come from the MAX row.
    const [tailProfiles, tailNicks] = await Promise.all([
        db.all(`SELECT UID AS uid, nick, squadron_name, clan_id, MAX(endtime_unix) AS endtime_unix
                FROM player_games_hist WHERE endtime_unix >= ? AND nick NOT LIKE 'coop/%'
                GROUP BY UID`, [tailStart]),
        db.all(`SELECT UID AS uid, nick, MAX(endtime_unix) AS last_seen
                FROM player_games_hist WHERE endtime_unix >= ? AND nick <> '' AND nick NOT LIKE 'coop/%'
                GROUP BY UID, nick`, [tailStart]),
    ]);
    for (const r of tailProfiles) addProfile(nextProfiles, r);
    for (const r of tailNicks) addNick(nextNicks, r.uid, r.nick, Number(r.last_seen));

    profiles = nextProfiles;
    nicksByUid = nextNicks;
    searchRows = rebuildSearchRows(nextNicks);
    const now = Date.now();
    tailAt = now;
    if (full) {
        fullAt = now;
        log.info('Player names loaded', { players: profiles.size, nicks: searchRows.length });
    }
}

function ensureLoaded() {
    const now = Date.now();
    const full = now - fullAt >= FULL_RELOAD_MS;
    if (!full && now - tailAt < TAIL_RELOAD_MS) return Promise.resolve();
    if (!loading) {
        loading = load(full)
            .catch((err) => log.error('Player names load failed', err))
            .finally(() => { loading = null; });
    }
    return fullAt ? Promise.resolve() : loading;
}

const profile = (uid) => profiles.get(String(uid)) || null;

// The display nick and squadron for leaderboards: roster nick first, then the
// nick of the last game.
function displayIdentity(uid) {
    const key = String(uid);
    const rosterHint = squadrons.rosterEntry(key);
    const last = profile(key);
    const nick = rosterHint ? rosterHint.nick : (last ? last.nick : key);
    return { nick, ...squadrons.resolveIdentity(rosterHint, last) };
}

// Spectra gave placeholder nicks such as "Dietrich3657" to new profiles
// before 2026-01-19. Drop those when they were not seen after that date.
const PLACEHOLDER_CUTOFF = 1768780800;
const isPlaceholderNick = (nick, lastSeen) => lastSeen < PLACEHOLDER_CUTOFF
    && nick.length >= 5 && nick.length <= 18 && /^[A-Z][a-z][A-Za-z0-9]*[0-9]$/.test(nick);

function nickHistory(uid) {
    return (nicksByUid.get(String(uid)) || [])
        .filter((n) => n.nick && !isPlaceholderNick(n.nick, n.last_seen))
        .sort((a, b) => (b.last_seen - a.last_seen) || a.nick.localeCompare(b.nick));
}

// Players whose nick (any nick they used) holds `term`. Exact matches
// first, then the most recent.
// keep(uid) limits the hits, for example to one squadron. With keep, an
// empty term matches every player.
function search(term, limit = 50, keep = null) {
    const q = String(term || '').trim().toLowerCase();
    if (!q && !keep) return [];
    const best = new Map(); // uid -> { exact, last_seen }
    for (const row of searchRows) {
        if (q && !row.lower.includes(q)) continue;
        if (keep && !best.has(row.uid) && !keep(row.uid)) continue;
        const hit = best.get(row.uid) || { exact: false, last_seen: 0 };
        hit.exact = hit.exact || row.lower === q;
        hit.last_seen = Math.max(hit.last_seen, row.last_seen);
        best.set(row.uid, hit);
    }
    return [...best.entries()]
        .sort((a, b) => (b[1].exact - a[1].exact) || (b[1].last_seen - a[1].last_seen))
        .slice(0, limit)
        .map(([uid]) => uid);
}

// Players who used exactly this nick, or a nick that starts with it, or one
// that holds it. The first step with a match wins.
function findByNick(term) {
    const q = String(term || '').trim().toLowerCase();
    if (!q) return [];
    for (const test of [(s) => s === q, (s) => s.startsWith(q), (s) => s.includes(q)]) {
        const uids = new Set();
        for (const row of searchRows) if (test(row.lower)) uids.add(row.uid);
        if (uids.size) return [...uids];
    }
    return [];
}

// ─── Identity for the player page and search ────────────────────────────

const clean = (v) => {
    if (v === null || v === undefined) return null;
    const t = String(v).trim();
    return t || null;
};

function currentSquadron(lastGame, rosterHint) {
    const rosterTime = rosterHint && rosterHint.updated_at != null ? Number(rosterHint.updated_at) : null;
    const gameTime = lastGame && lastGame.endtime_unix != null ? Number(lastGame.endtime_unix) : null;
    const useRoster = rosterHint && rosterHint.clan_id != null
        && (gameTime == null || (rosterTime != null && rosterTime >= gameTime));
    const clanId = useRoster
        ? Number(rosterHint.clan_id)
        : (lastGame && lastGame.clan_id != null ? Number(lastGame.clan_id) : null);
    const row = squadrons.clanRow(clanId) || squadrons.find(lastGame && lastGame.squadron_name);
    // When the roster shows a newer squadron, the last game's squadron is history.
    const gameName = !useRoster || (lastGame && Number(lastGame.clan_id) === clanId) ? lastGame && lastGame.squadron_name : null;
    const names = new Set();
    for (const n of [gameName, row && row.long_name, row && row.short_name, row && row.tag_name]) {
        const c = clean(n);
        if (c) names.add(c.toLowerCase());
    }
    return {
        squadron_name: clean(row && row.tag_name) || clean(lastGame && lastGame.squadron_name) || '',
        squadron_long_name: clean(row && row.long_name) || clean(lastGame && lastGame.squadron_name) || '',
        squadron_clan_id: row && row.clan_id != null ? Number(row.clan_id) : clanId,
        names,
    };
}

async function lastGame(uid) {
    return db.get(
        `SELECT nick, squadron_name, clan_id, endtime_unix FROM player_games_hist
         WHERE UID = ? AND nick NOT LIKE 'coop/%' ORDER BY endtime_unix DESC LIMIT 1`,
        [String(uid)]);
}

// Squadron names each player played under, newest first, for many players.
async function squadronHistory(uids) {
    const ids = [...new Set(uids.map(String))];
    const out = new Map(ids.map((u) => [u, []]));
    if (!ids.length) return out;
    const src = statsSource({ start: null, end: null }, [{ sql: `uid IN (${ids.map(() => '?').join(',')})`, params: ids }]);
    const rows = await db.all(
        `SELECT uid, squadron_name, NULLIF(clan_id, 0) AS clan_id, MAX(day) AS last_day
         FROM ${src.sql}
         WHERE squadron_name IS NOT NULL AND squadron_name <> '' AND squadron_name <> 'UNKNOWN'
         GROUP BY uid, squadron_name, clan_id
         ORDER BY last_day DESC, squadron_name`, src.params);
    for (const r of rows) out.get(String(r.uid)).push(r);
    return out;
}

function buildIdentity(uid, last, squadronRows) {
    const current = currentSquadron(last, squadrons.rosterEntry(uid));
    const currentNick = clean(last.nick) ? clean(last.nick).toLowerCase() : null;
    const seenNicks = new Set();
    const previousNicks = [];
    for (const n of nickHistory(uid)) {
        const key = n.nick.toLowerCase();
        if (key === currentNick || seenNicks.has(key)) continue;
        seenNicks.add(key);
        previousNicks.push(n.nick);
    }
    const seenSquadrons = new Set();
    const previousSquadrons = [];
    for (const r of squadronRows || []) {
        const row = squadrons.clanRow(r.clan_id) || squadrons.find(r.squadron_name);
        const name = clean(row && row.tag_name) || clean(r.squadron_name);
        if (!name) continue;
        const key = name.toLowerCase();
        if (current.names.has(key) || seenSquadrons.has(key)) continue;
        seenSquadrons.add(key);
        previousSquadrons.push(name);
    }
    return {
        uid: String(uid),
        nick: last.nick,
        previous_nicks: previousNicks,
        squadron_name: current.squadron_name,
        squadron_long_name: current.squadron_long_name,
        squadron_clan_id: current.squadron_clan_id,
        previous_squadron_names: previousSquadrons,
    };
}

module.exports = {
    ensureLoaded, profile, displayIdentity, search, findByNick, lastGame,
    squadronHistory, buildIdentity,
};
