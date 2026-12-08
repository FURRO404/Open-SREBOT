// Anonymous usage counters for API routes, in STORAGE/usage.db.
// One row per (kind, name): hit count, first and last use (unix seconds).
// Only the route pattern is stored ("GET /api/player/:uid"), never the
// parameters, the query or anything about the caller. The bot writes
// `command` rows to the same table (bot/storage/usage.py), the website
// `page`, `web` and `download` rows (web/lib/usage.js). The website also
// keeps search terms in their own table, search_terms (TermCounter below).
// Hits are counted in memory and written in one transaction per flush.
const sqlite3 = require('sqlite3');

const SCHEMA = `CREATE TABLE IF NOT EXISTS usage (
    kind       TEXT    NOT NULL,
    name       TEXT    NOT NULL,
    hits       INTEGER NOT NULL,
    first_used INTEGER NOT NULL,
    last_used  INTEGER NOT NULL,
    PRIMARY KEY (kind, name)
) WITHOUT ROWID`;

const UPSERT = `INSERT INTO usage (kind, name, hits, first_used, last_used) VALUES (?, ?, ?, ?, ?)
ON CONFLICT (kind, name) DO UPDATE SET
    hits = hits + excluded.hits,
    first_used = MIN(first_used, excluded.first_used),
    last_used = MAX(last_used, excluded.last_used)`;

const FLUSH_MS = 60 * 1000;

function run(db, sql, params = []) {
    return new Promise((resolve, reject) => db.run(sql, params, (err) => (err ? reject(err) : resolve())));
}

function open(file) {
    return new Promise((resolve, reject) => {
        const db = new sqlite3.Database(file, sqlite3.OPEN_READWRITE | sqlite3.OPEN_CREATE, (err) => {
            if (err) reject(err); else resolve(db);
        });
    });
}

class UsageCounter {
    constructor(file, kind, { log = null } = {}) {
        this.file = file;
        this.kind = kind;
        this.log = log;
        this.pending = new Map(); // name -> { hits, first, last }
        this.timer = null;
        this.flushing = null;
    }

    hit(name, now = Date.now()) {
        if (!name) return;
        const ts = Math.floor(now / 1000);
        const entry = this.pending.get(name);
        if (entry) {
            entry.hits += 1;
            entry.first = Math.min(entry.first, ts);
            entry.last = Math.max(entry.last, ts);
        } else {
            this.pending.set(name, { hits: 1, first: ts, last: ts });
        }
    }

    // Writes the pending hits. Resolves to the number of rows written.
    // On failure the hits are put back for the next flush.
    flush() {
        if (this.flushing) return this.flushing.then(() => this.flush());
        if (this.pending.size === 0) return Promise.resolve(0);
        const batch = this.pending;
        this.pending = new Map();
        this.flushing = this._write(batch)
            .then(() => batch.size)
            .catch((err) => {
                for (const [name, e] of batch) {
                    const cur = this.pending.get(name);
                    if (cur) {
                        cur.hits += e.hits;
                        cur.first = Math.min(cur.first, e.first);
                        cur.last = Math.max(cur.last, e.last);
                    } else {
                        this.pending.set(name, e);
                    }
                }
                if (this.log) this.log.warn('Usage flush failed', { error: err.message });
                return 0;
            })
            .finally(() => { this.flushing = null; });
        return this.flushing;
    }

    async _write(batch) {
        const db = await open(this.file);
        try {
            db.configure('busyTimeout', 5000);
            await run(db, 'PRAGMA journal_mode=WAL');
            await run(db, this.constructor.SCHEMA);
            await run(db, 'BEGIN');
            try {
                await this._writeRows(db, batch);
                await run(db, 'COMMIT');
            } catch (err) {
                await run(db, 'ROLLBACK').catch(() => {});
                throw err;
            }
        } finally {
            await new Promise((resolve) => db.close(() => resolve()));
        }
    }

    async _writeRows(db, batch) {
        for (const [name, e] of batch) {
            await run(db, UPSERT, [this.kind, name, e.hits, e.first, e.last]);
        }
    }

    start(intervalMs = FLUSH_MS) {
        if (!this.timer) {
            this.timer = setInterval(() => this.flush(), intervalMs);
            this.timer.unref();
        }
    }

    stop() {
        if (this.timer) clearInterval(this.timer);
        this.timer = null;
        return this.flush();
    }
}

UsageCounter.SCHEMA = SCHEMA;

// Search terms, one row per (kind, term): hits, first and last use. Only the
// term is kept (trimmed, lowercased, at most TERM_MAX chars), nothing about
// who searched. Terms shorter than TERM_MIN are not kept. Rows unused for
// maxAgeDays are deleted, and once the table holds maxRows rows new terms are
// dropped (known ones still count), so it cannot be flooded.
// For kinds in `typed` (as-you-type boxes) a term is dropped from a batch when
// a longer term starting with it came within TYPING_GAP_S after it: the
// keystrokes of one typing run count once, as the longest term.
const TERMS_SCHEMA = `CREATE TABLE IF NOT EXISTS search_terms (
    kind       TEXT    NOT NULL,
    term       TEXT    NOT NULL,
    hits       INTEGER NOT NULL,
    first_used INTEGER NOT NULL,
    last_used  INTEGER NOT NULL,
    PRIMARY KEY (kind, term)
) WITHOUT ROWID`;

const TERMS_UPSERT = `INSERT INTO search_terms (kind, term, hits, first_used, last_used)
SELECT $kind, $term, $hits, $first, $last
WHERE (SELECT COUNT(*) FROM search_terms) < $max
   OR EXISTS (SELECT 1 FROM search_terms WHERE kind = $kind AND term = $term)
ON CONFLICT (kind, term) DO UPDATE SET
    hits = hits + excluded.hits,
    first_used = MIN(first_used, excluded.first_used),
    last_used = MAX(last_used, excluded.last_used)`;

const TERM_MIN = 3;
const TERM_MAX = 64;
const TYPING_GAP_S = 10;
const PURGE_EVERY_MS = 60 * 60 * 1000;

function normalizeTerm(term) {
    if (typeof term !== 'string') return null;
    const t = term.trim().replace(/\s+/g, ' ').toLowerCase().slice(0, TERM_MAX);
    return t.length >= TERM_MIN ? t : null;
}

class TermCounter extends UsageCounter {
    constructor(file, { log = null, typed = [], maxRows = 5000, maxPending = 1000, maxAgeDays = 30 } = {}) {
        super(file, 'search', { log });
        this.typed = new Set(typed);
        this.maxRows = maxRows;
        this.maxPending = maxPending;
        this.maxAgeS = maxAgeDays * 86400;
        this.lastPurge = 0;
    }

    hit(kind, term, now = Date.now()) {
        const t = normalizeTerm(term);
        if (!kind || !t) return;
        const key = `${kind}\t${t}`;
        if (!this.pending.has(key) && this.pending.size >= this.maxPending) return;
        super.hit(key, now);
    }

    // With nothing pending, still purges old rows now and then.
    flush() {
        if (!this.flushing && this.pending.size === 0 && Date.now() - this.lastPurge >= PURGE_EVERY_MS) {
            this.flushing = this._write(new Map())
                .catch((err) => { if (this.log) this.log.warn('Search term purge failed', { error: err.message }); })
                .then(() => 0)
                .finally(() => { this.flushing = null; });
            return this.flushing;
        }
        return super.flush();
    }

    async _writeRows(db, batch) {
        const now = Math.floor(Date.now() / 1000);
        await run(db, 'DELETE FROM search_terms WHERE last_used < ?', [now - this.maxAgeS]);
        this.lastPurge = Date.now();
        const rows = [...batch].map(([key, e]) => {
            const [kind, term] = key.split('\t');
            return { kind, term, ...e };
        });
        for (const r of rows) {
            if (this.typed.has(r.kind) && rows.some((o) => o.kind === r.kind && o.term !== r.term
                && o.term.startsWith(r.term) && o.first >= r.last && o.first - r.last <= TYPING_GAP_S)) continue;
            await run(db, TERMS_UPSERT, {
                $kind: r.kind, $term: r.term, $hits: r.hits, $first: r.first, $last: r.last, $max: this.maxRows,
            });
        }
    }
}
TermCounter.SCHEMA = TERMS_SCHEMA;

// Express middleware: counts each request that matched a route, by method
// and route pattern. Unmatched requests (404s) are not counted.
function countRoutes(counter) {
    return (req, res, next) => {
        res.on('finish', () => {
            if (!req.route) return;
            counter.hit(`${req.method} ${req.baseUrl}${req.route.path}`);
        });
        next();
    };
}

module.exports = { UsageCounter, TermCounter, normalizeTerm, countRoutes, SCHEMA, TERMS_SCHEMA };
