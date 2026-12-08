// Pre-built SQB data exports.
//
// The builder writes one gzip NDJSON file per calendar month (UTC) and one per
// season into <STORAGE>/EXPORT/SQB/, plus manifest.json with the size, SHA-256
// and row counts of each file. A download of a range of periods is the
// concatenation of the cached files: concatenated gzip members are one valid
// gzip stream, and the NDJSON lines stay whole, so no range is ever built on
// request.
//
// Each file starts with a {"type":"period"} line, then {"type":"match"} lines
// (match_summary) and {"type":"player"} lines (player_games_hist). Only the
// fields the site already shows are exported: no team JSON blobs, no tokens.

const fs = require('fs');
const fsp = require('fs/promises');
const path = require('path');
const zlib = require('zlib');
const crypto = require('crypto');
const { once } = require('events');
const { Transform } = require('stream');
const { pipeline } = require('stream/promises');
const seasonsUtil = require('../../api/shared/seasons');

const SCHEMA_VERSION = 1;
const BATCH_ROWS = 5000;
const OPEN_PERIOD_MAX_AGE_SEC = 23 * 3600;
const LOCK_STALE_SEC = 6 * 3600;
const MAX_RANGE_PARTS = 60;

const MONTH_RE = /^(\d{4})-(0[1-9]|1[0-2])$/;
const SEASON_RE = /^\d{4}-(I|II|III|IV|V|VI|VII|VIII|IX|X)$/;
const KINDS = { month: MONTH_RE, season: SEASON_RE };

// [export field, column]. A column missing from an older database is skipped.
const MATCH_FIELDS = [
    ['session_id', 'session_id'], ['map_name', 'map_name'], ['mission_mode', 'mission_mode'],
    ['game_type', 'game_type'], ['endtime_unix', 'endtime_unix'],
    ['winning_sq', 'winning_sq'], ['losing_sq', 'losing_sq'],
    ['winning_clan_id', 'winning_clan_id'], ['losing_clan_id', 'losing_clan_id'],
];
const PLAYER_FIELDS = [
    ['session_id', 'session_id'], ['uid', 'UID'], ['nick', 'nick'],
    ['squadron', 'squadron_name'], ['squadron_tagged', 'squadron_tagged'], ['clan_id', 'clan_id'],
    ['vehicle', 'vehicle'], ['vehicle_internal', 'vehicle_internal'],
    ['ground_kills', 'ground_kills'], ['air_kills', 'air_kills'], ['assists', 'assists'],
    ['captures', 'captures'], ['deaths', 'deaths'], ['result', 'victor_bool'],
    ['endtime_unix', 'endtime_unix'],
];
// Same filter as the stats API: coop/AI rows are not player data.
const PLAYER_FILTER = "nick <> '' AND nick NOT LIKE 'coop/%'";

function exportRoot(storageRoot) {
    return path.join(storageRoot, 'EXPORT', 'SQB');
}

// ── Periods ──

function monthKey(ts) {
    const d = new Date(ts * 1000);
    return `${d.getUTCFullYear()}-${String(d.getUTCMonth() + 1).padStart(2, '0')}`;
}

function monthRange(key) {
    const m = MONTH_RE.exec(key);
    const y = Number(m[1]);
    const mo = Number(m[2]);
    return {
        start: Date.UTC(y, mo - 1, 1) / 1000,
        end: Date.UTC(y, mo, 1) / 1000 - 1,
    };
}

// Every month from the first data month to the current one, and every season
// from the site's season file that has started and overlaps the data.
function listPeriods(firstTs, now) {
    const out = [];
    if (firstTs) {
        let key = monthKey(firstTs);
        const last = monthKey(now);
        while (key <= last) {
            out.push({ kind: 'month', key, ...monthRange(key) });
            const { end } = monthRange(key);
            key = monthKey(end + 1);
        }
    }
    const seasons = seasonsUtil.getSeasons();
    for (const [key, s] of Object.entries(seasons)) {
        if (!SEASON_RE.test(key) || s.start > now) continue;
        if (firstTs && s.end < firstTs) continue;
        out.push({ kind: 'season', key, start: s.start, end: s.end });
    }
    return out;
}

function currentPeriods(now) {
    const seasons = seasonsUtil.getSeasons();
    const season = Object.entries(seasons).find(([, s]) => s.start <= now && now <= s.end);
    return { month: monthKey(now), season: season ? season[0] : null };
}

// ── SQLite ──

function openReadOnly(dbPath) {
    const sqlite3 = require('sqlite3');
    return new Promise((resolve, reject) => {
        const db = new sqlite3.Database(dbPath, sqlite3.OPEN_READONLY, (err) => (err ? reject(err) : resolve(db)));
    });
}

function all(db, sql, params = []) {
    return new Promise((resolve, reject) => db.all(sql, params, (err, rows) => (err ? reject(err) : resolve(rows))));
}

function closeDb(db) {
    return new Promise((resolve) => db.close(() => resolve()));
}

async function columnsOf(db, table) {
    const rows = await all(db, `PRAGMA table_info(${table})`);
    return new Set(rows.map(r => r.name));
}

function selectList(fields, columns) {
    return fields.filter(([, col]) => columns.has(col));
}

// ── Builder ──

async function fingerprint(db, period) {
    const [m] = await all(db,
        'SELECT COUNT(*) AS n, MAX(endtime_unix) AS last FROM match_summary WHERE endtime_unix BETWEEN ? AND ?',
        [period.start, period.end]);
    const [p] = await all(db,
        `SELECT COUNT(*) AS n, MAX(endtime_unix) AS last FROM player_games_hist WHERE endtime_unix BETWEEN ? AND ? AND ${PLAYER_FILTER}`,
        [period.start, period.end]);
    return { matches: m.n, players: p.n, key: `${m.n}:${m.last || 0}:${p.n}:${p.last || 0}` };
}

async function writePeriodFile(db, period, schema, finalPath) {
    const tmpPath = path.join(path.dirname(finalPath), `.${path.basename(finalPath)}.${process.pid}.tmp`);
    const hash = crypto.createHash('sha256');
    let bytes = 0;
    const gz = zlib.createGzip({ level: 9 });
    const tap = new Transform({
        transform(chunk, enc, cb) { hash.update(chunk); bytes += chunk.length; cb(null, chunk); },
    });
    const done = pipeline(gz, tap, fs.createWriteStream(tmpPath, { flags: 'w', flush: true }));
    done.catch(() => {});

    const write = async (obj) => {
        if (!gz.write(JSON.stringify(obj) + '\n')) {
            await Promise.race([once(gz, 'drain'), done]);
        }
    };

    const counts = { matches: 0, players: 0 };
    try {
        await write({
            type: 'period', schema: SCHEMA_VERSION, kind: period.kind, period: period.key,
            start: period.start, end: period.end, built_at: Math.floor(Date.now() / 1000),
        });
        counts.matches = await writeRows(db, write, period, 'match', 'match_summary', schema.match, '');
        counts.players = await writeRows(db, write, period, 'player', 'player_games_hist', schema.player,
            ` AND ${PLAYER_FILTER}`);
        gz.end();
        await done;
        await fsp.rename(tmpPath, finalPath);
    } catch (err) {
        gz.destroy();
        await fsp.rm(tmpPath, { force: true });
        throw err;
    }
    return { bytes, sha256: hash.digest('hex'), ...counts };
}

// Writes a table's rows in the period as `{type, ...fields}` lines, in rowid
// batches. Returns the number of rows.
async function writeRows(db, write, period, type, table, fields, extraWhere) {
    const cols = fields.map(([name, col]) => `${col} AS "${name}"`).join(', ');
    let lastRowid = -1;
    let count = 0;
    for (;;) {
        const rows = await all(db,
            `SELECT rowid AS _rowid, ${cols} FROM ${table}
             WHERE endtime_unix BETWEEN ? AND ?${extraWhere} AND rowid > ?
             ORDER BY rowid LIMIT ${BATCH_ROWS}`,
            [period.start, period.end, lastRowid]);
        for (const row of rows) {
            lastRowid = row._rowid;
            delete row._rowid;
            await write({ type, ...row });
        }
        count += rows.length;
        if (rows.length < BATCH_ROWS) return count;
    }
}

async function writeJsonAtomic(file, value) {
    const tmp = `${file}.${process.pid}.tmp`;
    await fsp.writeFile(tmp, JSON.stringify(value, null, 2) + '\n', { flush: true });
    await fsp.rename(tmp, file);
}

function readManifestFile(root) {
    try {
        const data = JSON.parse(fs.readFileSync(path.join(root, 'manifest.json'), 'utf8'));
        if (data && data.periods) return data;
    } catch { /* missing or unreadable: start over */ }
    return { schema: SCHEMA_VERSION, periods: { month: {}, season: {} } };
}

async function takeLock(root) {
    const lockPath = path.join(root, '.build.lock');
    try {
        const fh = await fsp.open(lockPath, 'wx');
        await fh.writeFile(`${process.pid} ${new Date().toISOString()}\n`);
        await fh.close();
        return lockPath;
    } catch (err) {
        if (err.code !== 'EEXIST') throw err;
        const st = await fsp.stat(lockPath);
        if (Date.now() - st.mtimeMs < LOCK_STALE_SEC * 1000) return null;
        await fsp.writeFile(lockPath, `${process.pid} ${new Date().toISOString()}\n`);
        return lockPath;
    }
}

// Decide whether a period needs a (re)build.
//  - never built, or its file is gone                      -> build
//  - open period (now inside it), copy older than maxAge   -> rebuild (daily refresh)
//  - closed period last built while it was still open      -> final rebuild (period change)
//  - closed period whose rows changed since the last build -> rebuild (late data)
function needsBuild(entry, period, fp, root, now, maxAgeSec, force) {
    if (force || !entry) return 'new';
    if (!fs.existsSync(path.join(root, entry.file))) return 'missing';
    const open = now <= period.end;
    if (open) return now - entry.built_at >= maxAgeSec ? 'refresh' : null;
    if (!entry.closed) return 'period-change';
    if (entry.fingerprint !== fp.key) return 'changed';
    return null;
}

async function buildExports({ storageRoot, dbPath, now = Math.floor(Date.now() / 1000), maxAgeSec = OPEN_PERIOD_MAX_AGE_SEC, force = false, log = console } = {}) {
    if (!storageRoot) throw new Error('storageRoot is required');
    const root = exportRoot(storageRoot);
    await fsp.mkdir(path.join(root, 'month'), { recursive: true });
    await fsp.mkdir(path.join(root, 'season'), { recursive: true });

    const lockPath = await takeLock(root);
    if (!lockPath) {
        log.warn('[SQB-EXPORT] another build holds the lock, skipping');
        return { skipped: true, built: [] };
    }

    const db = await openReadOnly(dbPath || path.join(storageRoot, 'sq_battles.db'));
    const built = [];
    try {
        const schema = {
            match: selectList(MATCH_FIELDS, await columnsOf(db, 'match_summary')),
            player: selectList(PLAYER_FIELDS, await columnsOf(db, 'player_games_hist')),
        };
        const manifest = readManifestFile(root);
        manifest.periods.month = manifest.periods.month || {};
        manifest.periods.season = manifest.periods.season || {};

        const current = currentPeriods(now);
        logPeriodChange(log, manifest.current || {}, current);
        const saveManifest = () => {
            manifest.schema = SCHEMA_VERSION;
            manifest.updated_at = Math.floor(Date.now() / 1000);
            return writeJsonAtomic(path.join(root, 'manifest.json'), manifest);
        };

        const [first] = await all(db, 'SELECT MIN(endtime_unix) AS ts FROM match_summary WHERE endtime_unix > 0');
        for (const period of listPeriods(first && first.ts, now)) {
            const entries = manifest.periods[period.kind];
            const fp = await fingerprint(db, period);
            if (!fp.matches && !fp.players) continue;
            const reason = needsBuild(entries[period.key], period, fp, root, now, maxAgeSec, force);
            if (!reason) continue;
            const startedAt = Date.now();
            entries[period.key] = await buildPeriod(db, period, schema, root, now, fp);
            const { file, bytes, matches, players } = entries[period.key];
            built.push({ kind: period.kind, key: period.key, reason, bytes, ms: Date.now() - startedAt });
            log.info(`[SQB-EXPORT] built ${file} (${reason}, ${matches} matches, ${players} player rows, ${bytes} bytes)`);
            // The manifest is saved after every file, so a crash keeps finished work.
            await saveManifest();
        }

        manifest.current = current;
        await saveManifest();
        return { skipped: false, built, current };
    } finally {
        await closeDb(db);
        await fsp.rm(lockPath, { force: true });
    }
}

function logPeriodChange(log, previous, current) {
    if (previous.month && previous.month !== current.month) {
        log.info(`[SQB-EXPORT] month changed ${previous.month} -> ${current.month}`);
    }
    if (previous.season !== undefined && previous.season !== current.season) {
        log.info(`[SQB-EXPORT] season changed ${previous.season} -> ${current.season}`);
    }
}

// Writes one period's file and returns its manifest entry.
async function buildPeriod(db, period, schema, root, now, fp) {
    const file = `${period.kind}/${period.key}.ndjson.gz`;
    const result = await writePeriodFile(db, period, schema, path.join(root, file));
    return {
        file,
        start: period.start,
        end: period.end,
        closed: now > period.end,
        built_at: now,
        bytes: result.bytes,
        sha256: result.sha256,
        matches: result.matches,
        players: result.players,
        fingerprint: fp.key,
    };
}

// ── Reader (web side) ──

let manifestCache = { root: null, mtimeMs: 0, data: null };

function loadManifest(storageRoot) {
    const root = exportRoot(storageRoot);
    const file = path.join(root, 'manifest.json');
    let st;
    try { st = fs.statSync(file); } catch { return null; }
    if (manifestCache.root === root && manifestCache.mtimeMs === st.mtimeMs) return manifestCache.data;
    try {
        const data = JSON.parse(fs.readFileSync(file, 'utf8'));
        manifestCache = { root, mtimeMs: st.mtimeMs, data };
        return data;
    } catch {
        return manifestCache.root === root ? manifestCache.data : null;
    }
}

// Periods of one kind, oldest first, with only the fields a client needs.
function listAvailable(manifest, kind) {
    const entries = (manifest && manifest.periods && manifest.periods[kind]) || {};
    return Object.entries(entries)
        .filter(([key, e]) => KINDS[kind].test(key) && e && typeof e.file === 'string')
        .sort((a, b) => a[1].start - b[1].start)
        .map(([key, e]) => ({
            key, start: e.start, end: e.end, closed: !!e.closed, built_at: e.built_at,
            bytes: e.bytes, sha256: e.sha256, matches: e.matches, players: e.players, file: e.file,
        }));
}

// Validates a download request. Returns { parts } or { error }.
function resolveRange(manifest, kind, from, to) {
    if (typeof kind !== 'string' || !Object.prototype.hasOwnProperty.call(KINDS, kind)) return { error: 'bad-kind' };
    if (typeof from !== 'string' || typeof to !== 'string') return { error: 'bad-range' };
    if (!KINDS[kind].test(from) || !KINDS[kind].test(to)) return { error: 'bad-range' };
    const list = listAvailable(manifest, kind);
    const i = list.findIndex(p => p.key === from);
    const j = list.findIndex(p => p.key === to);
    if (i < 0 || j < 0) return { error: 'not-available' };
    if (i > j) return { error: 'bad-order' };
    if (j - i + 1 > MAX_RANGE_PARTS) return { error: 'too-many' };
    return { parts: list.slice(i, j + 1) };
}

// Absolute path of a manifest file entry, or null if it would leave the export root.
function partPath(storageRoot, part) {
    const root = path.resolve(exportRoot(storageRoot));
    if (!/^(month|season)\/[0-9A-Za-z-]+\.ndjson\.gz$/.test(part.file)) return null;
    const full = path.resolve(root, part.file);
    return full.startsWith(root + path.sep) ? full : null;
}

module.exports = {
    buildExports, loadManifest, listAvailable, resolveRange, partPath, exportRoot,
    listPeriods, currentPeriods, monthKey, monthRange, needsBuild,
    MAX_RANGE_PARTS, MONTH_RE, SEASON_RE,
};
