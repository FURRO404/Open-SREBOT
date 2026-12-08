// Match rows, replay files and the scoreboard context.
const fs = require('fs');
const path = require('path');
const zlib = require('zlib');
const { promisify } = require('util');
const { config, db, wlDb, pointsDb, log } = require('./core');
const squadrons = require('./squadrons');
const { normalizeVehicleName } = require('./vehicles');

const gunzip = promisify(zlib.gunzip);

// A team JSON column is gzip (Buffer) or plain text.
function parseJsonColumn(data) {
    if (data === null || data === undefined) return null;
    try {
        if (Buffer.isBuffer(data)) return JSON.parse(zlib.gunzipSync(data).toString('utf-8'));
        return JSON.parse(data);
    } catch (err) {
        return null;
    }
}

const clean = (v) => {
    if (v === null || v === undefined) return null;
    const t = String(v).trim();
    return t || null;
};
const toUid = (v) => (v === null || v === undefined || v === '' ? null : String(v));
const toClanId = (v) => {
    if (v === null || v === undefined || v === '') return null;
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
};

function normalizePlayer(p) {
    if (!p || typeof p !== 'object') return null;
    const internal = clean(p.vehicle_internal) || clean(p.vehicle);
    const display = clean(p.vehicle_new) || clean(p.vehicle);
    const out = {
        uid: toUid(p.uid),
        nick: clean(p.nick) || '',
        fake_nick: p.fake_nick ?? null,
        vehicle_internal: internal,
        vehicle: display ? normalizeVehicleName(display) : internal,
        air_kills: Number(p.air_kills || 0),
        ground_kills: Number(p.ground_kills || 0),
        assists: Number(p.assists || 0),
        deaths: Number(p.deaths || 0),
        captures: Number(p.captures || 0),
        score: Number(p.score || 0),
    };
    if (p.spawn_order !== undefined) out.spawn_order = p.spawn_order;
    return out;
}

// useLookup = false keeps the identity given in `fallback` (scoreboard path).
function normalizeTeam(team, fallback = {}, useLookup = true) {
    if (!team || typeof team !== 'object') return null;
    const seeded = {
        ...team,
        squadron: team.squadron ?? fallback.squadron ?? null,
        squadron_tagged: team.squadron_tagged ?? fallback.squadron_tagged ?? null,
        squadron_long: team.squadron_long ?? fallback.squadron_long ?? null,
        clan_id: team.clan_id ?? fallback.clan_id ?? null,
    };
    const id = useLookup ? squadrons.teamIdentity(seeded) : {
        clan_id: seeded.clan_id ?? null,
        short_name: seeded.squadron || '',
        tag_name: seeded.squadron_tagged || seeded.squadron || '',
        long_name: seeded.squadron_long || seeded.squadron || '',
    };
    return {
        team_index: team.team_index ?? null,
        clan_id: toClanId(id.clan_id),
        squadron: clean(id.short_name) || clean(seeded.squadron) || '',
        squadron_tagged: clean(id.tag_name) || clean(seeded.squadron_tagged) || clean(seeded.squadron) || '',
        squadron_long: clean(id.long_name),
        players: Array.isArray(team.players) ? team.players.map(normalizePlayer).filter(Boolean) : [],
    };
}

// One match_summary row in the shape of /api/live and /api/games/search.
// `full` = false leaves out the player lists (smaller reply).
function formatMatchRow(row, full = true) {
    const win = normalizeTeam(parseJsonColumn(row.winning_team_json), { squadron: row.winning_sq });
    const lose = normalizeTeam(parseJsonColumn(row.losing_team_json), { squadron: row.losing_sq });
    const brief = (t) => (t ? { ...t, players: undefined, player_count: t.players.length } : t);
    return {
        session_id: row.session_id,
        map_name: row.map_name,
        endtime_unix: row.endtime_unix,
        endtime_iso: new Date(row.endtime_unix * 1000).toISOString(),
        winning_squadron: row.winning_sq,
        losing_squadron: row.losing_sq,
        winning_tag: clean(win && win.squadron_tagged) || row.winning_sq,
        losing_tag: clean(lose && lose.squadron_tagged) || row.losing_sq,
        winning_team: full ? win : brief(win),
        losing_team: full ? lose : brief(lose),
        game_type: row.game_type || '',
    };
}

const MATCH_COLUMNS = 'session_id, map_name, endtime_unix, winning_sq, losing_sq, winning_team_json, losing_team_json, game_type';

// ─── Replay files ───────────────────────────────────────────────────────
// scoreboard_data.json is the replay without the per-entity tracks (about
// 5% of the size, no gunzip). The bot writes it next to replay_data.json.gz.

function replayDir(sessionId) {
    const sid = String(sessionId).toLowerCase();
    const a = path.join(config.REPLAYS_PATH, 'SRE', sid);
    if (fs.existsSync(a)) return a;
    const b = path.join(config.REPLAYS_PATH, sid);
    return fs.existsSync(b) ? b : a;
}

function replayAvailable(sessionId) {
    const dir = replayDir(sessionId);
    return fs.existsSync(path.join(dir, 'replay_data.json.gz')) || fs.existsSync(path.join(dir, 'scoreboard_data.json'));
}

async function readReplay(sessionId) {
    const dir = replayDir(sessionId);
    try {
        const text = await fs.promises.readFile(path.join(dir, 'scoreboard_data.json'), 'utf-8');
        return JSON.parse(text);
    } catch (err) {
        if (err.code !== 'ENOENT') log.warn('Bad scoreboard_data.json', { sessionId, error: err.message });
    }
    try {
        const data = JSON.parse(await gunzip(await fs.promises.readFile(path.join(dir, 'replay_data.json.gz'))));
        delete data.entities;
        return data;
    } catch (err) {
        if (err.code !== 'ENOENT') log.warn('Failed to read replay JSON', { sessionId, error: err.message });
        return null;
    }
}

// ─── Scoreboard context ─────────────────────────────────────────────────

async function scoreboardContext(sessionId) {
    const [replay, matchRow] = await Promise.all([
        readReplay(sessionId),
        db.get(`SELECT session_id, map_name, endtime_unix, received_unix, winning_sq, losing_sq,
                       winning_team_json, losing_team_json, game_type
                FROM match_summary WHERE session_id = ?`, [sessionId]),
    ]);
    if (!replay && !matchRow) return null;

    let teams = Array.isArray(replay && replay.teams) ? replay.teams.slice(0, 2).map((t) => ({ ...(t || {}) })) : [];
    if (!teams.length && matchRow) {
        teams = [parseJsonColumn(matchRow.winning_team_json), parseJsonColumn(matchRow.losing_team_json)]
            .filter(Boolean).map((t) => ({ ...t }));
    }
    const identities = teams.map((t) => squadrons.teamIdentity(t));
    const teamsOut = teams.map((t, i) => ({
        ...(normalizeTeam(t, {
            squadron: identities[i].short_name,
            squadron_tagged: identities[i].tag_name,
            squadron_long: identities[i].long_name,
            clan_id: identities[i].clan_id,
        }, false) || {}),
        squadron_identity: identities[i],
    }));

    const clanIds = teamsOut.map((t) => (t.clan_id != null ? Number(t.clan_id) : null)).filter((c) => c != null);
    const ph = (list) => list.map(() => '?').join(',');
    const longNames = teamsOut.map((t) => String(t.squadron_long || '').trim()).filter(Boolean);
    const shortTexts = teams.map((t) => String(t.squadron || '').trim()).filter(Boolean);

    const pointsWhere = [];
    const pointsParams = [sessionId];
    if (clanIds.length) { pointsWhere.push(`clan_id IN (${ph(clanIds)})`); pointsParams.push(...clanIds); }
    if (longNames.length) { pointsWhere.push(`(clan_id IS NULL AND squadron IN (${ph(longNames)}))`); pointsParams.push(...longNames); }
    const wlWhere = [];
    const wlParams = [];
    if (clanIds.length) { wlWhere.push(`clan_id IN (${ph(clanIds)})`); wlParams.push(...clanIds); }
    if (shortTexts.length) { wlWhere.push(`(clan_id IS NULL AND squadron IN (${ph(shortTexts)}))`); wlParams.push(...shortTexts); }

    const [pointsRows, wlRows] = await Promise.all([
        pointsWhere.length ? pointsDb.all(
            `SELECT clan_id, squadron, diffs_json, diff_total, updated_json FROM game_cache
             WHERE game_id = ? AND (${pointsWhere.join(' OR ')})`, pointsParams) : [],
        wlWhere.length ? wlDb.all(
            `SELECT clan_id, squadron, wins, losses FROM wl_standings WHERE ${wlWhere.join(' OR ')}`, wlParams) : [],
    ]);

    const findIdentity = (row, names) => identities.find((e) =>
        (row.clan_id != null && e.clan_id != null && Number(e.clan_id) === Number(row.clan_id))
        || names.some((n) => e[n] === row.squadron)) || {
        clan_id: row.clan_id != null ? Number(row.clan_id) : null,
        short_name: row.squadron, tag_name: row.squadron, long_name: row.squadron,
    };

    const pointsDiffs = {};
    for (const row of pointsRows) {
        const identity = findIdentity(row, ['long_name']);
        const key = String(identity.short_name || row.squadron);
        pointsDiffs[key] = {
            squadron_identity: identity,
            points_diff: parseJsonColumn(row.diffs_json) || {},
            diff_total: Number(row.diff_total || 0),
            current_points: parseJsonColumn(row.updated_json) || {},
            key,
        };
    }
    const wl = {};
    for (const team of teamsOut) {
        const identity = team.squadron_identity;
        const key = String(identity.short_name || team.squadron || '');
        if (identity.long_name && !pointsDiffs[key]) {
            pointsDiffs[key] = { squadron_identity: identity, points_diff: {}, diff_total: 0, current_points: {}, key };
        }
        wl[key] = { squadron_identity: identity, wins: 0, losses: 0, key };
    }
    for (const row of wlRows) {
        const identity = findIdentity(row, ['short_name', 'long_name', 'tag_name']);
        const key = String(identity.short_name || row.squadron);
        wl[key] = { squadron_identity: identity, wins: Number(row.wins || 0), losses: Number(row.losses || 0), key };
    }

    const winner = (replay && replay.winning_team_squadron) || (matchRow && matchRow.winning_sq) || null;
    const loser = (replay && replay.losing_team_squadron) || (matchRow && matchRow.losing_sq) || null;
    return {
        session_id: String(sessionId),
        match_details: {
            utc_timestamp: Number((matchRow && matchRow.endtime_unix) || (replay && replay.end_ts) || 0),
            session_id: String(sessionId),
            received_unix: Number(matchRow && matchRow.received_unix) || undefined,
        },
        map_name: (matchRow && matchRow.map_name) || (replay && replay.map) || null,
        game_type: (matchRow && matchRow.game_type) || (replay && replay.mode) || null,
        winner,
        loser,
        is_draw: Boolean(replay && (replay.draw || replay.is_draw)),
        teams: teamsOut,
        wl,
        points_diffs: pointsDiffs,
        replay: replay || { available: false, chat_log: [], battle_log: [], teams: teamsOut },
    };
}

// "[Conquest #1] Foo" and "Gamemode Foo" -> key "foo", display "Foo".
function normalizeMapName(raw) {
    if (!raw) return null;
    let s = String(raw).trim()
        .replace(/^\s*\[[^\]]+\]\s*/, '')
        .replace(/^\s*gamemode\s+/i, '')
        .replace(/\s+/g, ' ')
        .trim();
    if (!s) return null;
    return { key: s.toLowerCase(), display: s.replace(/\b([a-z])/g, (m) => m.toUpperCase()) };
}

module.exports = {
    parseJsonColumn, normalizeTeam, formatMatchRow, MATCH_COLUMNS, replayAvailable, readReplay,
    scoreboardContext, normalizeMapName, toUid,
};
