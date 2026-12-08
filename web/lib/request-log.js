// Request log in STORAGE/requests.db, to tell bots from humans: one row per
// page or API request (static files are served before it and never reach
// it), including the ones the gate or the rate limit turns away.
//
// A row holds the time, the method and route pattern (never the URL, the
// query or ids), the status, the user agent (capped), whether the request
// carried a valid site or Turnstile cookie, whether it came through
// Cloudflare, and a hash of the client address. The hash is keyed with a
// random salt that lives only in memory and changes every UTC day (and on
// restart), so hashes link requests within one day only and the address
// cannot be recovered. Rows go to the database in batches; rows older than
// MAX_AGE_DAYS are deleted, and the table never holds more than maxRows.
// Nothing here may fail or slow a request: hit() only appends to a capped
// in-memory list, and every error is swallowed.
const crypto = require('crypto');
const fs = require('fs');
const sqlite3 = require('sqlite3');

const SCHEMA = `CREATE TABLE IF NOT EXISTS requests (
    id         INTEGER PRIMARY KEY,
    ts         INTEGER NOT NULL,
    day        TEXT    NOT NULL,
    kind       TEXT    NOT NULL,
    route      TEXT    NOT NULL,
    status     INTEGER NOT NULL,
    ua         TEXT    NOT NULL,
    client     TEXT    NOT NULL,
    site_ok    INTEGER NOT NULL,
    ts_ok      INTEGER NOT NULL,
    via_cf     INTEGER NOT NULL
)`;
const INSERT = `INSERT INTO requests (ts, day, kind, route, status, ua, client, site_ok, ts_ok, via_cf)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`;

const UA_MAX = 200;
const MAX_AGE_DAYS = 14;
const FLUSH_MS = 10 * 1000;

function run(db, sql, params = []) {
    return new Promise((resolve, reject) => db.run(sql, params, (err) => (err ? reject(err) : resolve())));
}

function utcDay(now) {
    return new Date(now).toISOString().slice(0, 10);
}

class RequestLog {
    constructor(file, {
        log = null, maxRows = 200_000, maxPending = 5000, maxBytes = 128 * 1024 * 1024, maxAgeDays = MAX_AGE_DAYS,
    } = {}) {
        this.file = file;
        this.log = log;
        this.maxRows = maxRows;
        this.maxPending = maxPending;
        this.maxBytes = maxBytes;
        this.maxAgeS = maxAgeDays * 86400;
        this.pending = [];
        this.dropped = 0;
        this.saltDay = '';
        this.salt = null;
        this.flushing = null;
        this.timer = null;
        this.db = null;
    }

    // Salted hash of a client address; the salt is replaced each UTC day.
    hashClient(ip, now = Date.now()) {
        const day = utcDay(now);
        if (day !== this.saltDay) {
            this.salt = crypto.randomBytes(32);
            this.saltDay = day;
        }
        return crypto.createHmac('sha256', this.salt).update(String(ip || '')).digest('hex').slice(0, 16);
    }

    hit(entry, now = Date.now()) {
        try {
            const { kind, route, status, ua, ip, siteOk, turnstileOk, viaCloudflare } = entry;
            if (this.pending.length >= this.maxPending) {
                this.dropped++;
                return;
            }
            const agent = String(ua || '').replace(/[\x00-\x1f\x7f]/g, ' ').slice(0, UA_MAX);
            this.pending.push([
                Math.floor(now / 1000), utcDay(now), String(kind), String(route), Number(status) || 0,
                agent, this.hashClient(ip, now), siteOk ? 1 : 0, turnstileOk ? 1 : 0, viaCloudflare ? 1 : 0,
            ]);
        } catch {
            // never let logging touch the request
        }
    }

    // Writes the pending rows in one transaction. Resolves to the number of
    // rows written; on failure the batch is dropped (it is only a log).
    flush() {
        if (this.flushing) return this.flushing;
        if (this.pending.length === 0) return Promise.resolve(0);
        const batch = this.pending;
        this.pending = [];
        this.flushing = this._write(batch)
            .then(() => batch.length)
            .catch((err) => {
                if (this.log) this.log.warn('Request log flush failed', { error: err.message });
                return 0;
            })
            .finally(() => { this.flushing = null; });
        return this.flushing;
    }

    async _open() {
        if (this.db) return this.db;
        const db = await new Promise((resolve, reject) => {
            const d = new sqlite3.Database(this.file, sqlite3.OPEN_READWRITE | sqlite3.OPEN_CREATE, (err) => {
                if (err) reject(err); else resolve(d);
            });
        });
        db.configure('busyTimeout', 2000);
        await run(db, 'PRAGMA auto_vacuum=INCREMENTAL');
        await run(db, 'PRAGMA journal_mode=WAL');
        await run(db, SCHEMA);
        await run(db, 'CREATE INDEX IF NOT EXISTS requests_ts ON requests (ts)');
        this.db = db;
        return db;
    }

    async _write(batch) {
        let size = 0;
        try { size = fs.statSync(this.file).size; } catch { /* not created yet */ }
        const db = await this._open();
        const full = size >= this.maxBytes;
        await run(db, 'BEGIN');
        try {
            const cutoff = Math.floor(Date.now() / 1000) - this.maxAgeS;
            await run(db, 'DELETE FROM requests WHERE ts < ?', [cutoff]);
            if (!full) for (const row of batch) await run(db, INSERT, row);
            await run(db, 'DELETE FROM requests WHERE id <= (SELECT MAX(id) FROM requests) - ?', [this.maxRows]);
            await run(db, 'COMMIT');
        } catch (err) {
            await run(db, 'ROLLBACK').catch(() => {});
            throw err;
        }
        await run(db, 'PRAGMA incremental_vacuum').catch(() => {});
        if (full) throw new Error(`request log over ${this.maxBytes} bytes, batch dropped`);
    }

    start(intervalMs = FLUSH_MS) {
        if (!this.timer) {
            this.timer = setInterval(() => this.flush(), intervalMs);
            this.timer.unref();
        }
    }

    async stop() {
        if (this.timer) clearInterval(this.timer);
        this.timer = null;
        await this.flush();
        if (this.db) {
            const db = this.db;
            this.db = null;
            await new Promise((resolve) => db.close(() => resolve()));
        }
    }
}

// The route pattern a request would reach, for requests that ended before a
// route ran (blocked by the gate or the rate limit). Walks the app's routers
// without running anything; '(none)' when no route matches.
function routePattern(app, req) {
    if (req.route) return `${req.baseUrl}${req.route.path}`;
    const method = req.method.toLowerCase();
    const walk = (stack) => {
        for (const layer of stack || []) {
            if (layer.route) {
                if ((layer.route.methods[method] || layer.route.methods._all || (method === 'head' && layer.route.methods.get))
                    && layer.regexp && layer.regexp.test(req.path)) return layer.route.path;
            } else if (layer.name === 'router' && layer.handle && layer.regexp && layer.regexp.fast_slash) {
                const found = walk(layer.handle.stack);
                if (found) return found;
            }
        }
        return null;
    };
    try {
        const found = walk(app._router && app._router.stack);
        return found ? String(found) : '(none)';
    } catch {
        return '(none)';
    }
}

// Express middleware: logs each request that reaches it once it finishes.
function logRequests(requestLog, app, security) {
    return (req, res, next) => {
        res.on('finish', () => {
            try {
                const { ip, viaCloudflare } = security.clientAddress(req);
                const cookies = security.sessionCookieFlags(req);
                const kind = req.usageKind === 'page' ? 'page' : security.isApiPath(req.path) ? 'api' : 'other';
                requestLog.hit({
                    kind,
                    route: `${req.method} ${routePattern(app, req)}`,
                    status: res.statusCode,
                    ua: req.headers['user-agent'],
                    ip,
                    siteOk: cookies.site,
                    turnstileOk: cookies.turnstile,
                    viaCloudflare,
                });
            } catch {
                // never let logging touch the request
            }
        });
        next();
    };
}

module.exports = { RequestLog, logRequests, routePattern, SCHEMA, UA_MAX, MAX_AGE_DAYS };
