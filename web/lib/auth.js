// War Thunder sign-in: the api.llamaz.dev client (module wt.auth.v1), the
// pending sign-in cookie and the local sessions in STORAGE/sessions.db.
//
//   POST /wt/auth/v1/sessions       -> {session_id, link_url, expires_at}
//   GET  /wt/auth/v1/sessions/{id}  -> {status: pending|complete|failed|expired,
//                                       gaijin_user_id?, completed_at?}
//
// The visitor logs in on Gaijin's own page behind `link_url`, so no credential
// reaches this site. There is no webhook and no return URL: the browser polls
// until the session resolves.
const crypto = require('crypto');
const fetch = require('node-fetch');
const sqlite3 = require('sqlite3');
const { config, log } = require('./config');
const { getClientIp, parseCookies, readCookie, buildCookie } = require('./security');

// ── api.llamaz.dev ──────────────────────────────────────────────────────────

const LLAMAZ_AUTH_PREFIX = '/wt/auth/v1';
const LLAMAZ_TIMEOUT_MS = 10_000;
// The API's own session lifetime; the pending cookie dies with the link.
const LLAMAZ_SESSION_TTL_SECONDS = 15 * 60;

// The API allows 20 session creations per minute per key, and the key may be
// shared with other services. Five per process leaves them headroom and turns
// a burst into "try again in a moment" instead of a 429 on the shared key.
const LLAMAZ_CREATE_LIMIT = 5;
const LLAMAZ_CREATE_WINDOW_MS = 60_000;
const llamazCreations = [];

class LlamazError extends Error {
    /** @param {'no_credentials'|'not_found'|'rate_limited'|'upstream'} code */
    constructor(code, message) {
        super(message);
        this.name = 'LlamazError';
        this.code = code;
    }
}

async function llamazRequest(method, path) {
    if (!config.LLAMAZ_API_KEY) throw new LlamazError('no_credentials', 'LLAMAZ_API_KEY is not set');

    let response;
    try {
        response = await fetch(`${config.LLAMAZ_API_BASE}${path}`, {
            method,
            headers: { 'Authorization': `Bearer ${config.LLAMAZ_API_KEY}`, 'Accept': 'application/json' },
            signal: AbortSignal.timeout(LLAMAZ_TIMEOUT_MS),
        });
    } catch (err) {
        throw new LlamazError('upstream', `could not reach ${config.LLAMAZ_API_BASE}: ${err.message}`);
    }

    if (response.ok) {
        const data = await response.json().catch(() => null);
        if (!data || typeof data !== 'object') {
            throw new LlamazError('upstream', `${method} ${path} returned an unusable body`);
        }
        return data;
    }

    // Errors are `{error, code}`, but a proxy in front may answer with HTML.
    const body = (await response.json().catch(() => null)) || {};
    const detail = body.error || response.statusText || '';
    const suffix = body.code ? ` (${body.code})` : '';
    if (response.status === 401 || response.status === 403) {
        throw new LlamazError('no_credentials', `api.llamaz.dev rejected our key: ${detail}${suffix}`);
    }
    if (response.status === 404) {
        // "No such session" and "another service's session" look the same on
        // purpose; callers treat both as expired.
        throw new LlamazError('not_found', `no such sign-in session${suffix}`);
    }
    if (response.status === 429) {
        const retryAfter = response.headers.get('retry-after');
        throw new LlamazError('rate_limited',
            `api.llamaz.dev rate limited us${retryAfter ? `, retry after ${retryAfter}s` : ''}${suffix}`);
    }
    throw new LlamazError('upstream', `api.llamaz.dev failed with ${response.status}: ${detail}${suffix}`);
}

/** Open a sign-in session. Returns `{session_id, link_url, expires_at}`. */
async function createSignInSession() {
    const now = Date.now();
    while (llamazCreations.length && now - llamazCreations[0] > LLAMAZ_CREATE_WINDOW_MS) {
        llamazCreations.shift();
    }
    if (llamazCreations.length >= LLAMAZ_CREATE_LIMIT) {
        throw new LlamazError('rate_limited', 'too many sign-in sessions started in the last minute');
    }
    // Counted before the call: failed creates still use the shared key.
    llamazCreations.push(now);
    const data = await llamazRequest('POST', `${LLAMAZ_AUTH_PREFIX}/sessions`);
    if (!data.session_id || !data.link_url) {
        throw new LlamazError('upstream', 'the sign-in API returned no session');
    }
    return data;
}

/** Read a sign-in session once; the caller polls. */
function readSignInSession(sessionId) {
    return llamazRequest('GET', `${LLAMAZ_AUTH_PREFIX}/sessions/${encodeURIComponent(sessionId)}`);
}

// ── The pending sign-in cookie ──────────────────────────────────────────────
//
// The llamaz session id resolves to somebody's identity, so it lives in an
// httpOnly cookie, never in a URL, and the client cannot name another
// session. SameSite=Lax, not Strict: the visitor comes back from Gaijin's tab.

const PENDING_COOKIE = 'srebot_pending';

function buildPendingAuthCookie(sessionId) {
    return buildCookie(PENDING_COOKIE, encodeURIComponent(sessionId), LLAMAZ_SESSION_TTL_SECONDS, 'Lax');
}

function readPendingAuthSessionId(req) {
    return String(readCookie(req, PENDING_COOKIE)).trim();
}

// Clears both names, appended so it composes with the session cookie.
function clearPendingAuthCookie(res) {
    res.append('Set-Cookie', [
        `__Host-${PENDING_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax; Secure`,
        `${PENDING_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax` + (config.IS_PRODUCTION ? '; Secure' : ''),
    ]);
}

// ── Local sessions (sessions.db) ────────────────────────────────────────────
//
// The `spectra_session_id` column keeps its old name: CREATE TABLE IF NOT
// EXISTS does not alter a live database. It holds the llamaz session id.

const SESSION_COOKIE_NAME = 'srebot_session';
const SESSION_TTL_MS = 5 * 24 * 60 * 60 * 1000;

let sessionsDb = null;

function openSessionsDb() {
    sessionsDb = new sqlite3.Database(config.SESSIONS_DB_PATH);
    sessionsDb.serialize(() => {
        sessionsDb.run(`CREATE TABLE IF NOT EXISTS sessions (
            token_hash TEXT PRIMARY KEY,
            uid TEXT NOT NULL,
            nick TEXT NOT NULL,
            ip TEXT NOT NULL,
            spectra_session_id TEXT,
            created_at INTEGER NOT NULL,
            last_seen_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            revoked_at INTEGER,
            user_agent TEXT
        )`);
        sessionsDb.run('CREATE INDEX IF NOT EXISTS idx_sessions_uid_active ON sessions(uid, revoked_at, expires_at)');
        sessionsDb.run('CREATE INDEX IF NOT EXISTS idx_sessions_expiry ON sessions(expires_at)');
    });
}

function sessionsRun(sql, params = []) {
    return new Promise((resolve, reject) => {
        sessionsDb.run(sql, params, function (err) {
            if (err) return reject(err);
            resolve(this);
        });
    });
}

function sessionsGet(sql, params = []) {
    return new Promise((resolve, reject) => {
        sessionsDb.get(sql, params, (err, row) => (err ? reject(err) : resolve(row || null)));
    });
}

const hashSessionToken = (token) => crypto.createHash('sha256').update(token).digest('hex');

const sessionCookieOptions = () => ({
    httpOnly: true,
    sameSite: 'Lax',
    secure: config.IS_PRODUCTION,
    path: '/',
});

function setSessionCookie(res, token) {
    res.cookie(SESSION_COOKIE_NAME, token, { ...sessionCookieOptions(), maxAge: SESSION_TTL_MS });
}

function clearSessionCookie(res) {
    res.clearCookie(SESSION_COOKIE_NAME, sessionCookieOptions());
}

function authUserResponse(row) {
    return {
        signedIn: true,
        uid: row.uid,
        nick: row.nick,
        playerUrl: `/players/${encodeURIComponent(row.uid)}`,
    };
}

// The session of the request, bound to the address it was created from.
async function getCurrentSession(req) {
    const token = parseCookies(req.headers.cookie || '')[SESSION_COOKIE_NAME];
    if (!token || token.length < 32) return null;
    const tokenHash = hashSessionToken(token);
    const now = Math.floor(Date.now() / 1000);
    const row = await sessionsGet(
        `SELECT token_hash, uid, nick, ip, expires_at, revoked_at
         FROM sessions
         WHERE token_hash = ? AND revoked_at IS NULL AND expires_at > ?`,
        [tokenHash, now]
    );
    if (!row || row.ip !== getClientIp(req)) return null;
    sessionsRun('UPDATE sessions SET last_seen_at = ? WHERE token_hash = ?', [now, tokenHash])
        .catch(err => log.warn('[AUTH] Failed to update session last_seen_at:', err.message));
    return row;
}

async function createLocalSession({ uid, nick, ip, linkSessionId, userAgent }) {
    const token = crypto.randomBytes(32).toString('base64url');
    const now = Math.floor(Date.now() / 1000);
    const expiresAt = Math.floor((Date.now() + SESSION_TTL_MS) / 1000);
    await sessionsRun(
        `INSERT INTO sessions
         (token_hash, uid, nick, ip, spectra_session_id, created_at, last_seen_at, expires_at, revoked_at, user_agent)
         VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)`,
        [hashSessionToken(token), String(uid), String(nick || uid), ip, linkSessionId || null,
            now, now, expiresAt, userAgent ? String(userAgent).slice(0, 500) : null]
    );
    return { token, row: { uid: String(uid), nick: String(nick || uid), expires_at: expiresAt } };
}

async function revokeSessionsForUid(uid) {
    await sessionsRun('UPDATE sessions SET revoked_at = ? WHERE uid = ? AND revoked_at IS NULL',
        [Math.floor(Date.now() / 1000), String(uid)]);
}

// Sets req.authUser and res.locals.authUser for a signed-in visitor.
async function sessionMiddleware(req, res, next) {
    res.locals.authUser = null;
    try {
        const session = await getCurrentSession(req);
        if (session) {
            req.authUser = session;
            res.locals.authUser = authUserResponse(session);
        }
    } catch (err) {
        log.warn('[AUTH] Failed to read current session:', err.message);
    }
    next();
}

module.exports = {
    LlamazError,
    createSignInSession,
    readSignInSession,
    buildPendingAuthCookie,
    readPendingAuthSessionId,
    clearPendingAuthCookie,
    openSessionsDb,
    setSessionCookie,
    clearSessionCookie,
    authUserResponse,
    createLocalSession,
    revokeSessionsForUid,
    sessionMiddleware,
};
