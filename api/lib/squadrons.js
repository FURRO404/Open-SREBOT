// Squadron directory (squadrons_data) and member roster (squadron_members),
// held in memory and reloaded every 10 minutes.
const { squadronsDb, log } = require('./core');

const RELOAD_MS = 10 * 60 * 1000;

let lookup = {};             // name, lower-case name or String(clan_id) -> row
let byClanId = new Map();    // clan_id -> row
let roster = new Map();      // uid -> { nick, clan_id, tag_name, short_name, updated_at }
let loadedAt = 0;
let loading = null;

async function load() {
    const [rows, members] = await Promise.all([
        squadronsDb.all(`SELECT clan_id, long_name, short_name, tag_name, members, clanrating FROM squadrons_data`),
        squadronsDb.all(`SELECT uid, nick, clan_id, updated_at FROM squadron_members`),
    ]);
    const nextLookup = {};
    const nextById = new Map();
    const add = (key, row) => {
        if (key === undefined || key === null || key === '') return;
        nextLookup[key] = row;
        const lower = String(key).toLowerCase();
        if (!(lower in nextLookup)) nextLookup[lower] = row;
    };
    for (const row of rows) {
        add(row.long_name, row);
        add(row.short_name, row);
        add(row.tag_name, row);
        if (row.clan_id != null) {
            add(String(row.clan_id), row);
            nextById.set(Number(row.clan_id), row);
        }
    }
    // A uid can sit under more than one clan_id; keep the freshest row.
    const nextRoster = new Map();
    for (const m of members) {
        const prev = nextRoster.get(m.uid);
        if (prev && prev.updated_at != null && m.updated_at != null && prev.updated_at >= m.updated_at) continue;
        const sq = m.clan_id != null ? nextById.get(Number(m.clan_id)) : null;
        nextRoster.set(m.uid, {
            nick: m.nick,
            clan_id: m.clan_id != null ? Number(m.clan_id) : null,
            tag_name: sq ? sq.tag_name : null,
            short_name: sq ? sq.short_name : null,
            updated_at: m.updated_at != null ? Number(m.updated_at) : null,
        });
    }
    lookup = nextLookup;
    byClanId = nextById;
    roster = nextRoster;
    loadedAt = Date.now();
    log.info('Squadron directory loaded', { squadrons: rows.length, members: members.length });
}

function ensureLoaded() {
    if (Date.now() - loadedAt < RELOAD_MS) return Promise.resolve();
    if (!loading) {
        loading = load()
            .catch((err) => log.error('Squadron directory load failed', err))
            .finally(() => { loading = null; });
    }
    // The first load blocks; later reloads run in the background.
    return loadedAt ? Promise.resolve() : loading;
}

function find(key) {
    if (key === undefined || key === null || key === '') return null;
    return lookup[key] || lookup[String(key).trim()] || lookup[String(key).trim().toLowerCase()] || null;
}

const clanRow = (clanId) => (clanId != null ? byClanId.get(Number(clanId)) || null : null);
const rosterEntry = (uid) => roster.get(String(uid)) || null;

// Resolve a URL parameter (name, tag or clan_id) to the clan_id and the
// name forms that pre-migration rows can carry.
function resolveFilter(input) {
    const raw = input == null ? '' : String(input).trim();
    const variants = new Set(raw ? [raw] : []);
    const row = find(raw);
    let clanId = null;
    if (row) {
        if (row.clan_id != null) clanId = Number(row.clan_id);
        for (const name of [row.long_name, row.short_name, row.tag_name]) if (name) variants.add(name);
    }
    return { clanId, row, variants: [...variants] };
}

// A player's current squadron. Two signals can disagree: the roster sync
// (squadron_members) and the squadron of the last tracked game. The more
// recent one wins.
function resolveIdentity(rosterHint, lastGame) {
    const rosterTime = rosterHint && rosterHint.updated_at != null ? Number(rosterHint.updated_at) : null;
    const gameTime = lastGame && lastGame.endtime_unix != null ? Number(lastGame.endtime_unix) : null;
    const useRoster = rosterHint && rosterHint.clan_id != null
        && (gameTime == null || (rosterTime != null && rosterTime >= gameTime));

    let clanId = null;
    let tagName = null;
    let shortName = null;
    if (useRoster) {
        clanId = rosterHint.clan_id;
        tagName = rosterHint.tag_name || null;
        shortName = rosterHint.short_name || null;
    }
    const rawTag = tagName || (lastGame ? lastGame.squadron_name : null);
    if ((!clanId || !tagName || !shortName) && rawTag) {
        const sq = find(rawTag);
        if (sq) {
            clanId = clanId || sq.clan_id || null;
            tagName = sq.tag_name || tagName || rawTag;
            shortName = sq.short_name || shortName || null;
        } else if (!tagName) {
            tagName = rawTag;
        }
    }
    return { clan_id: clanId, tag_name: tagName, short_name: shortName };
}

// Identity for one match team (from the stored team JSON).
function teamIdentity(team) {
    let hit = null;
    for (const key of [team && team.squadron, team && team.squadron_tagged, team && team.squadron_long]) {
        hit = find(key) || (key ? lookup[String(key).trim().toUpperCase()] : null);
        if (hit) break;
    }
    return {
        clan_id: hit ? hit.clan_id ?? null : null,
        short_name: (hit && hit.short_name) || (team && team.squadron) || '',
        tag_name: (hit && hit.tag_name) || (team && (team.squadron_tagged || team.squadron)) || '',
        long_name: (hit && hit.long_name) || (team && (team.squadron_long || team.squadron)) || '',
    };
}

function formatResolution(input, row, resolvedBy) {
    if (!row) {
        return {
            input, resolved: false, resolved_by: resolvedBy, clan_id: null,
            short_name: input, tag_name: input, long_name: '<unresolved>',
        };
    }
    return {
        input,
        resolved: true,
        resolved_by: resolvedBy,
        clan_id: row.clan_id ?? null,
        short_name: row.short_name || input,
        tag_name: row.tag_name || row.short_name || input,
        long_name: row.long_name || '<unresolved>',
    };
}

const allRows = () => [...byClanId.values()];

module.exports = {
    ensureLoaded, find, clanRow, rosterEntry, resolveFilter, resolveIdentity,
    teamIdentity, formatResolution, allRows,
};
