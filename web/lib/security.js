// Request guards: the client address, CORS, the rate limit, security
// headers, the Turnstile check and the signed site-session cookies that gate
// /api/*.
const crypto = require('crypto');
const https = require('https');
const net = require('net');
const cors = require('cors');
const { config, log } = require('./config');

// ── Client address ──────────────────────────────────────────────────────────

// Cloudflare edge ranges, from https://www.cloudflare.com/ips-v4 and
// https://www.cloudflare.com/ips-v6. CLOUDFLARE_IPS (comma separated CIDRs)
// replaces the list without a code change when Cloudflare adds a range.
const DEFAULT_CLOUDFLARE_RANGES = [
    '173.245.48.0/20', '103.21.244.0/22', '103.22.200.0/22', '103.31.4.0/22',
    '141.101.64.0/18', '108.162.192.0/18', '190.93.240.0/20', '188.114.96.0/20',
    '197.234.240.0/22', '198.41.128.0/17', '162.158.0.0/15', '104.16.0.0/13',
    '104.24.0.0/14', '172.64.0.0/13', '131.0.72.0/22',
    '2400:cb00::/32', '2606:4700::/32', '2803:f800::/32', '2405:b500::/32',
    '2405:8100::/32', '2a06:98c0::/29', '2c0f:f248::/32',
];

// Addresses a local reverse proxy (Traefik on the Docker network) connects from.
const LOCAL_PROXY_RANGES = [
    '127.0.0.0/8', '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16',
    '::1/128', 'fc00::/7', 'fe80::/10',
];

function buildBlockList(cidrs) {
    const list = new net.BlockList();
    for (const cidr of cidrs) {
        const [addr, bits] = String(cidr).trim().split('/');
        const family = net.isIP(addr);
        if (!family || bits === undefined) continue;
        list.addSubnet(addr, Number(bits), family === 6 ? 'ipv6' : 'ipv4');
    }
    return list;
}

const envRanges = config.CLOUDFLARE_IPS.split(',').map(s => s.trim()).filter(Boolean);
const cloudflareList = buildBlockList(envRanges.length ? envRanges : DEFAULT_CLOUDFLARE_RANGES);
const localProxyList = buildBlockList(LOCAL_PROXY_RANGES);

function normalizeIp(value) {
    if (!value) return '';
    let ip = String(value).trim();
    if (ip.startsWith('::ffff:') && net.isIP(ip.slice(7)) === 4) ip = ip.slice(7);
    return net.isIP(ip) ? ip : '';
}

function inList(list, ip) {
    const family = net.isIP(ip);
    if (!family) return false;
    return list.check(ip, family === 6 ? 'ipv6' : 'ipv4');
}

// The address of the client that made the request.
//
// The app sits behind Traefik, which connects from a private Docker address
// and appends the address it saw to X-Forwarded-For. That last entry is the
// edge peer. CF-Connecting-IP is used only when that edge peer is a
// Cloudflare address; from anyone else it is a forged header and is ignored,
// as are X-Real-IP and the client-supplied part of X-Forwarded-For.
// viaCloudflare tells whether that edge peer is a Cloudflare address.
function clientAddress(req) {
    const socketIp = normalizeIp(req.socket && req.socket.remoteAddress);
    let peer = socketIp;
    if (inList(localProxyList, socketIp)) {
        const header = req.headers['x-forwarded-for'];
        const hops = String(Array.isArray(header) ? header.join(',') : header || '')
            .split(',').map(normalizeIp).filter(Boolean);
        if (hops.length) peer = hops[hops.length - 1];
    }
    if (inList(cloudflareList, peer)) {
        const cfIp = normalizeIp(req.headers['cf-connecting-ip']);
        return { ip: cfIp || peer, viaCloudflare: true };
    }
    return { ip: peer, viaCloudflare: false };
}

function getClientIp(req) {
    return clientAddress(req).ip;
}

function parseCookies(cookieHeader) {
    const out = {};
    if (!cookieHeader) return out;
    for (const part of cookieHeader.split(';')) {
        const idx = part.indexOf('=');
        if (idx === -1) continue;
        const key = part.slice(0, idx).trim();
        const val = part.slice(idx + 1).trim();
        if (!key) continue;
        try {
            out[key] = decodeURIComponent(val);
        } catch {
            out[key] = val;
        }
    }
    return out;
}

// The Origin (or Referer) origin of a request, '' when it has neither.
function sourceOrigin(req) {
    const origin = req.get('Origin');
    if (origin) return origin;
    const referer = req.get('Referer');
    if (!referer) return '';
    try { return new URL(referer).origin; } catch { return ''; }
}

// ── CORS ────────────────────────────────────────────────────────────────────

const CORS_DENIED = 'Not allowed by CORS policy';
const API_CORS_DENIED = 'API access restricted to authorized domains only';

function corsOrigin(message, label) {
    return (origin, callback) => {
        if (!origin || config.ALLOWED_ORIGINS.includes(origin)) return callback(null, true);
        log.warn(`[CORS] Blocked ${label} request from origin: ${origin}`);
        callback(new Error(message));
    };
}

const siteCors = cors({
    origin: corsOrigin(CORS_DENIED, 'general'),
    credentials: true,
    methods: ['GET', 'POST', 'HEAD', 'OPTIONS'],
    allowedHeaders: ['Content-Type', 'Authorization', 'X-Requested-With'],
    exposedHeaders: ['X-Total-Count'],
    maxAge: 86400,
});

// The stricter policy of the read-only /api routes.
const apiCors = cors({
    origin: corsOrigin(API_CORS_DENIED, 'API'),
    credentials: false,
    methods: ['GET', 'OPTIONS'],
    allowedHeaders: ['Content-Type', 'X-Requested-With'],
    maxAge: 3600,
});

function corsErrorHandler(err, req, res, next) {
    if (err.message === CORS_DENIED || err.message === API_CORS_DENIED) {
        return res.status(403).json({ error: 'Access denied', message: 'Resource not available' });
    }
    next(err);
}

// ── Rate limit: 100 requests per client per minute ──────────────────────────

const RATE_WINDOW_MS = 60_000;
const RATE_MAX = 100;
const rateLimitMap = new Map();

setInterval(() => {
    const now = Date.now();
    for (const [ip, data] of rateLimitMap) {
        if (now > data.resetTime + 300_000) rateLimitMap.delete(ip);
    }
}, 300_000).unref();

function rateLimit(req, res, next) {
    const ip = getClientIp(req);
    const now = Date.now();
    const entry = rateLimitMap.get(ip);
    if (!entry || now > entry.resetTime) {
        rateLimitMap.set(ip, { count: 1, resetTime: now + RATE_WINDOW_MS });
        return next();
    }
    if (entry.count >= RATE_MAX) {
        return res.status(429).json({ error: 'Too many requests, please try again later.' });
    }
    entry.count++;
    next();
}

// ── Heavy routes and crawlers ───────────────────────────────────────────────
//
// Routes that hit the stats API or render images get a tighter per-client
// limit on top of the one above, and obvious scraper user agents are turned
// away from them. Link-preview and search bots pass the agent check (they
// still count against the limits). `/` and the light pages are not touched,
// so uptime checks and link previews of the home page keep working.

const HEAVY_LIMIT = { max: 15, windowMs: 10_000 };
const PAGE_LIMIT = { max: 30, windowMs: 60_000 };

// Paths are lowercased first. The minimap and map background images under
// /api/match/ are plain files a list page loads many of, so they are not heavy.
function isHeavyPath(p) {
    if (/^\/api\/match\/(minimap|background)\//.test(p)) return false;
    return /^\/api\/(data|match|analytics|leaderboard)\//.test(p)
        || /^\/(players|squadron)\/[^/]+\/recap\//.test(p);
}

// Server-rendered detail pages.
function isDetailPage(p) {
    return /^\/(players|squadrons|games)\/[^/]+\/?$/.test(p);
}

const PREVIEW_AGENTS = /discordbot|twitterbot|facebookexternalhit|slackbot|telegrambot|whatsapp|linkedinbot|googlebot|bingbot|applebot|duckduckbot|redditbot|embedly|skypeuripreview|mastodon/i;
const SCRAPER_AGENTS = /curl|wget|python|go-http-client|java\/|okhttp|httpclient|libwww|scrapy|httpx|aiohttp|node-fetch|axios|undici|headless|phantomjs|selenium|puppeteer|playwright|gptbot|chatgpt|claudebot|claude-web|anthropic|ccbot|bytespider|amazonbot|ahrefs|semrush|mj12bot|dotbot|petalbot|yandex|baiduspider|dataforseo|blexbot|serpstat|barkrowler|imagesift|bot\b|bot\/|crawler|spider/i;

function isScraperAgent(ua) {
    const agent = String(ua || '').trim();
    if (!agent) return true;
    if (PREVIEW_AGENTS.test(agent)) return false;
    return SCRAPER_AGENTS.test(agent);
}

function windowLimiter({ max, windowMs }) {
    const hits = new Map();
    setInterval(() => {
        const now = Date.now();
        for (const [key, entry] of hits) if (now > entry.resetTime) hits.delete(key);
    }, 60_000).unref();
    // Returns 0 when allowed, else the seconds to wait.
    return (key) => {
        const now = Date.now();
        const entry = hits.get(key);
        if (!entry || now > entry.resetTime) {
            hits.set(key, { count: 1, resetTime: now + windowMs });
            return 0;
        }
        if (entry.count >= max) return Math.max(1, Math.ceil((entry.resetTime - now) / 1000));
        entry.count++;
        return 0;
    };
}

const heavyLimiter = windowLimiter(HEAVY_LIMIT);
const pageLimiter = windowLimiter(PAGE_LIMIT);

function deny(req, res, status, message, retryAfter) {
    if (retryAfter) res.setHeader('Retry-After', String(retryAfter));
    if (isApiPath(req.path)) return res.status(status).json({ error: message });
    return res.status(status).type('text/plain').send(message);
}

function heavyRouteGuard(req, res, next) {
    const p = apiPath(req.path);
    const heavy = isHeavyPath(p);
    const detail = !heavy && isDetailPage(p);
    if (!heavy && !detail) return next();
    if (isScraperAgent(req.headers['user-agent'])) return deny(req, res, 403, 'Access denied');
    const wait = (heavy ? heavyLimiter : pageLimiter)(getClientIp(req));
    if (wait) return deny(req, res, 429, 'Too many requests, please try again later.', wait);
    next();
}

// ── Cache-Control ───────────────────────────────────────────────────────────
//
// Static files are served before this with their own long cache. Everything
// else defaults to no caching by shared caches: /api, /auth and /data get
// `no-store` unless the route set its own policy, and a `public` policy there
// becomes `private` (browser cache only), except for the open map and icon
// images. Pages default to `private, no-cache`.

function isPrivatePath(p) {
    return /^\/(api|auth|data)(\/|$)/.test(p);
}

function cacheControl(req, res, next) {
    const lowerPath = apiPath(req.path);
    const writeHead = res.writeHead;
    res.writeHead = function patchedWriteHead(...args) {
        try {
            const current = String(res.getHeader('Cache-Control') || '');
            if (isPrivatePath(lowerPath)) {
                if (!current) res.setHeader('Cache-Control', 'no-store');
                else if (/\bpublic\b/.test(current) && !PUBLIC_API_PATHS.some((re) => re.test(lowerPath))) {
                    res.setHeader('Cache-Control', current.replace(/\bpublic\b/, 'private'));
                }
            } else if (!current) {
                res.setHeader('Cache-Control', 'private, no-cache');
            }
        } catch {
            // headers already sent
        }
        return writeHead.apply(this, args);
    };
    next();
}

// ── Security headers ────────────────────────────────────────────────────────

const PAGE_CSP =
    "default-src 'self'; " +
    "script-src 'self' 'unsafe-inline' https://challenges.cloudflare.com https://static.cloudflareinsights.com https://cdn.jsdelivr.net; " +
    "style-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com https://fonts.googleapis.com; " +
    "font-src 'self' data: https://cdnjs.cloudflare.com https://fonts.gstatic.com; " +
    "img-src 'self' data: https:; " +
    "media-src 'self' blob:; " +
    "connect-src 'self' https://challenges.cloudflare.com https://cloudflareinsights.com; " +
    `frame-src https://challenges.cloudflare.com${config.REPLAY_VIEWER_URL ? ` ${config.REPLAY_VIEWER_URL}` : ''}; ` +
    "frame-ancestors 'none';";

// Express routes match without case, so /API/x reaches the /api/x handler.
// Every /api check lowercases the path the same way.
function apiPath(p) {
    return p.toLowerCase();
}
function isApiPath(p) {
    return apiPath(p).startsWith('/api/');
}

function securityHeaders(req, res, next) {
    res.setHeader('X-Frame-Options', 'DENY');
    res.setHeader('X-Content-Type-Options', 'nosniff');
    res.setHeader('X-XSS-Protection', '1; mode=block');
    res.setHeader('Referrer-Policy', 'strict-origin-when-cross-origin');
    res.removeHeader('X-Powered-By');
    if (config.IS_PRODUCTION) {
        res.setHeader('Strict-Transport-Security', 'max-age=31536000; includeSubDomains; preload');
    }
    res.setHeader('Content-Security-Policy', isApiPath(req.path)
        ? "default-src 'none'; frame-ancestors 'none';"
        : PAGE_CSP);
    res.setHeader('X-DNS-Prefetch-Control', 'off');
    res.setHeader('X-Download-Options', 'noopen');
    res.setHeader('X-Permitted-Cross-Domain-Policies', 'none');
    next();
}

// ── Turnstile and the site session ──────────────────────────────────────────
//
// Passing the Turnstile check sets two signed cookies: a Turnstile session
// (1 hour) and a site session (SITE_SESSION_TTL_SECONDS). /api/* needs both
// when TURNSTILE_SECRET_KEY is set. Both are HMACs keyed from the secret.

const TURNSTILE_VERIFY_URL = 'https://challenges.cloudflare.com/turnstile/v0/siteverify';
const TURNSTILE_MAX_TOKEN_LENGTH = 2048;
const TURNSTILE_TOKEN_MAX_AGE_MS = 5 * 60 * 1000;
const TURNSTILE_SESSION_TTL_SECONDS = 60 * 60;
const SECRET = config.TURNSTILE_SECRET_KEY;

function cookieKey(label) {
    return SECRET ? crypto.createHash('sha256').update(`${label}|${SECRET}`).digest() : null;
}
const TURNSTILE_HMAC_KEY = cookieKey('srebot-turnstile-session');
const SITE_HMAC_KEY = cookieKey('srebot-site-session');

const TURNSTILE_COOKIE = 'srebot_turnstile';
const SITE_COOKIE = 'srebot_site';

// `__Host-` names need Secure, so they are used in production only. Both
// names are read, so a cookie set before a NODE_ENV change still counts.
function cookieName(base) {
    return config.IS_PRODUCTION ? `__Host-${base}` : base;
}

function readCookie(req, base) {
    const cookies = parseCookies(req.headers.cookie || '');
    return cookies[`__Host-${base}`] || cookies[base] || '';
}

function sign(key, value) {
    return key ? crypto.createHmac('sha256', key).update(value).digest('base64url') : '';
}

function buildCookie(base, value, maxAge, sameSite = 'Strict') {
    const parts = [`${cookieName(base)}=${value}`, 'Path=/', `Max-Age=${maxAge}`, 'HttpOnly', `SameSite=${sameSite}`];
    if (config.IS_PRODUCTION) parts.push('Secure');
    return parts.join('; ');
}

// `<expiresAt>.<nonce>.<signature>`. The nonce names the Turnstile pass, so
// limits can follow one pass across addresses (see sessionGuard).
function buildTurnstileSessionCookie() {
    if (!TURNSTILE_HMAC_KEY) return '';
    const expiresAt = Math.floor(Date.now() / 1000) + TURNSTILE_SESSION_TTL_SECONDS;
    const nonce = crypto.randomBytes(16).toString('base64url');
    return buildCookie(TURNSTILE_COOKIE, `${expiresAt}.${nonce}.${sign(TURNSTILE_HMAC_KEY, `${expiresAt}.${nonce}`)}`,
        TURNSTILE_SESSION_TTL_SECONDS);
}

function buildSiteSessionCookie() {
    if (!SITE_HMAC_KEY) return '';
    const expiresAt = Math.floor(Date.now() / 1000) + config.SITE_SESSION_TTL_SECONDS;
    const nonce = crypto.randomBytes(16).toString('base64url');
    return buildCookie(SITE_COOKIE, `${expiresAt}.${nonce}.${sign(SITE_HMAC_KEY, `${expiresAt}.${nonce}`)}`,
        config.SITE_SESSION_TTL_SECONDS);
}

function safeEqual(a, b) {
    if (!b || a.length !== b.length) return false;
    try {
        return crypto.timingSafeEqual(Buffer.from(a), Buffer.from(b));
    } catch {
        return false;
    }
}

function notExpired(expiresAtStr) {
    const expiresAt = Number(expiresAtStr);
    return Number.isFinite(expiresAt) && expiresAt >= Math.floor(Date.now() / 1000);
}

// The nonce of a valid Turnstile cookie, '' when there is none.
function turnstileNonce(req) {
    if (!TURNSTILE_HMAC_KEY) return '';
    const parts = readCookie(req, TURNSTILE_COOKIE).split('.');
    if (parts.length !== 3) return '';
    const [expiresAt, nonce, signature] = parts;
    if (!notExpired(expiresAt)) return '';
    if (!/^[A-Za-z0-9_-]{16,64}$/.test(nonce)) return '';
    return safeEqual(signature, sign(TURNSTILE_HMAC_KEY, `${Number(expiresAt)}.${nonce}`)) ? nonce : '';
}

// ── One Turnstile pass, many clients ────────────────────────────────────────
//
// The cookies are bearer tokens: copied to other machines they keep working.
// So each Turnstile pass (its cookie nonce) is followed across requests: once
// it shows up from more than SESSION_MAX_CLIENTS addresses it is revoked (the
// page gate asks for a new pass), and all its /api requests together share
// one rate limit, wherever they come from.
const SESSION_MAX_CLIENTS = 8;
const SESSION_RATE = { max: 300, windowMs: 60_000 };
const sessions = new Map(); // nonce -> { clients: Set, revoked, count, resetTime, expires }

setInterval(() => {
    const now = Date.now();
    for (const [nonce, entry] of sessions) if (now > entry.expires) sessions.delete(nonce);
}, 5 * 60_000).unref();

function isTurnstileSessionVerified(req) {
    if (!SECRET) return true;
    const nonce = turnstileNonce(req);
    if (!nonce) return false;
    const entry = sessions.get(nonce);
    return !(entry && entry.revoked);
}

// 0 when the request may go on, 403 when its pass is revoked, 429 when the
// pass is over its rate.
function trackSession(req) {
    const nonce = turnstileNonce(req);
    if (!nonce) return 0;
    const now = Date.now();
    let entry = sessions.get(nonce);
    if (!entry) {
        entry = { clients: new Set(), revoked: false, count: 0, resetTime: now + SESSION_RATE.windowMs,
            expires: now + TURNSTILE_SESSION_TTL_SECONDS * 1000 };
        sessions.set(nonce, entry);
    }
    if (entry.revoked) return 403;
    entry.clients.add(getClientIp(req));
    if (entry.clients.size > SESSION_MAX_CLIENTS) {
        entry.revoked = true;
        entry.clients.clear();
        log.warn('[TURNSTILE] Session revoked: used from too many addresses');
        return 403;
    }
    if (now > entry.resetTime) {
        entry.count = 0;
        entry.resetTime = now + SESSION_RATE.windowMs;
    }
    entry.count++;
    return entry.count > SESSION_RATE.max ? 429 : 0;
}

function isSiteSessionVerified(req) {
    if (!SITE_HMAC_KEY) return false;
    const parts = readCookie(req, SITE_COOKIE).split('.');
    if (parts.length !== 3) return false;
    const [expiresAt, nonce, signature] = parts;
    if (!notExpired(expiresAt)) return false;
    if (!/^[A-Za-z0-9_-]{16,64}$/.test(nonce)) return false;
    return safeEqual(signature, sign(SITE_HMAC_KEY, `${Number(expiresAt)}.${nonce}`));
}

function siteSessionStatus(req) {
    const turnstileVerified = isTurnstileSessionVerified(req);
    const siteVerified = isSiteSessionVerified(req);
    return {
        verified: turnstileVerified && siteVerified,
        canIssueSiteSession: turnstileVerified && !siteVerified && Boolean(SITE_HMAC_KEY),
    };
}

// Which session cookies the request carries with a valid signature: `site`
// and `turnstile`. Unlike the gate, false when no secret is set.
function sessionCookieFlags(req) {
    return {
        site: isSiteSessionVerified(req),
        turnstile: Boolean(turnstileNonce(req)),
    };
}

function sessionCookies() {
    return [buildTurnstileSessionCookie(), buildSiteSessionCookie()];
}

function callSiteverify(token, remoteIp, idempotencyKey) {
    return new Promise((resolve) => {
        const params = new URLSearchParams();
        params.set('secret', SECRET);
        params.set('response', token);
        if (remoteIp && remoteIp !== 'unknown') params.set('remoteip', remoteIp);
        if (idempotencyKey) params.set('idempotency_key', idempotencyKey);
        const payload = params.toString();
        const url = new URL(TURNSTILE_VERIFY_URL);
        const request = https.request({
            method: 'POST',
            hostname: url.hostname,
            path: url.pathname,
            headers: {
                'content-type': 'application/x-www-form-urlencoded',
                'content-length': Buffer.byteLength(payload),
            },
            timeout: config.TURNSTILE_VERIFY_TIMEOUT_MS,
        }, (response) => {
            const chunks = [];
            response.on('data', (chunk) => chunks.push(chunk));
            response.on('end', () => {
                try {
                    resolve({ ok: true, data: JSON.parse(Buffer.concat(chunks).toString('utf8')) });
                } catch {
                    resolve({ ok: false, error: 'Invalid Turnstile response' });
                }
            });
            response.on('error', (error) => resolve({ ok: false, error: error.message || 'Turnstile read failed' }));
        });
        request.on('timeout', () => request.destroy(new Error('Turnstile verification timed out')));
        request.on('error', (error) => resolve({ ok: false, error: error.message || 'Turnstile request failed' }));
        request.write(payload);
        request.end();
    });
}

const backoff = (attempt) => new Promise((resolve) => setTimeout(resolve, 2 ** attempt * 250));

// A token Cloudflare accepted must still match the expected action and be fresh.
function checkPassedToken(data, expectedAction) {
    if (expectedAction && data.action && data.action !== expectedAction) {
        log.warn(`Turnstile action mismatch: expected ${expectedAction}, got ${data.action}`);
        return { success: false, error: 'Action mismatch', codes: ['action-mismatch'] };
    }
    if (data.challenge_ts) {
        const ageMs = Date.now() - Date.parse(data.challenge_ts);
        if (Number.isFinite(ageMs) && ageMs > TURNSTILE_TOKEN_MAX_AGE_MS) {
            log.warn(`Turnstile token age ${(ageMs / 1000).toFixed(1)}s exceeds limit`);
            return { success: false, error: 'Token expired', codes: ['stale-token'] };
        }
    }
    return { success: true, data };
}

async function verifyTurnstileToken(token, remoteIp, { expectedAction, maxRetries = 2 } = {}) {
    if (!SECRET) return { success: true, data: { skipped: true } };
    if (!token || typeof token !== 'string') {
        return { success: false, error: 'Missing Turnstile token', codes: ['missing-input-response'] };
    }
    if (token.length > TURNSTILE_MAX_TOKEN_LENGTH) {
        return { success: false, error: 'Turnstile token too long', codes: ['invalid-input-response'] };
    }
    const idempotencyKey = crypto.randomUUID();
    let lastResult = null;
    for (let attempt = 1; attempt <= maxRetries; attempt++) {
        const call = await callSiteverify(token, remoteIp, idempotencyKey);
        lastResult = call;
        if (call.ok) {
            const data = call.data || {};
            if (!data.success) {
                const codes = Array.isArray(data['error-codes']) ? data['error-codes'] : [];
                if (codes.includes('internal-error') && attempt < maxRetries) {
                    await backoff(attempt);
                    continue;
                }
                return { success: false, error: 'Turnstile verification failed', codes };
            }
            return checkPassedToken(data, expectedAction);
        }
        if (attempt < maxRetries) await backoff(attempt);
    }
    log.error('Turnstile verification failed after retries:', lastResult?.error);
    return { success: false, error: 'Turnstile verification unavailable', codes: ['internal-error'] };
}

// Media that pages load through <img> or CSS (no fetch, so no session
// check): type icons, minimaps and map backgrounds. None carries player data.
const PUBLIC_API_PATHS = [
    /^\/api\/match\/minimap\/[a-zA-Z0-9_]+$/,
    /^\/api\/match\/background\/[^/]+$/,
    /^\/api\/icons\/type\/[a-zA-Z0-9_-]+$/,
];

// /api/* needs a same-origin request with both session cookies, except the
// Turnstile endpoints themselves, /api/stats and the media above.
function requireSiteSession(req, res, next) {
    if (!isApiPath(req.path)) return next();
    const lowerPath = apiPath(req.path);
    const normalizedPath = lowerPath.replace(/\/+$/, '');
    if (normalizedPath === '/api/turnstile/verify' || normalizedPath === '/api/turnstile/session') return next();
    if (normalizedPath.startsWith('/api/stats')) return next();
    if (PUBLIC_API_PATHS.some((re) => re.test(lowerPath))) return next();
    if (!SECRET) return next();

    const origin = sourceOrigin(req);
    if (origin && !config.ALLOWED_ORIGINS.includes(origin)) {
        log.warn(`[TURNSTILE] Blocked cross-origin API request from ${origin} to ${req.path}`);
        return res.status(403).json({ error: 'Access denied' });
    }
    if (!isSiteSessionVerified(req)) return res.status(403).json({ error: 'Site session required' });
    if (!isTurnstileSessionVerified(req)) return res.status(403).json({ error: 'Turnstile session required' });
    const verdict = trackSession(req);
    if (verdict === 403) return res.status(403).json({ error: 'Turnstile session required' });
    if (verdict === 429) return res.status(429).json({ error: 'Too many requests, please try again later.' });
    next();
}

// Same-origin check for state-changing POSTs outside /api (the sign-in
// routes). cors() alone does not stop a simple cross-site POST from arriving.
function requireSameOrigin(req, res, next) {
    const origin = sourceOrigin(req);
    if (origin && !config.ALLOWED_ORIGINS.includes(origin)) {
        log.warn(`[AUTH] Blocked cross-origin request from ${origin} to ${req.path}`);
        return res.status(403).json({ error: 'Access denied' });
    }
    next();
}

module.exports = {
    DEFAULT_CLOUDFLARE_RANGES,
    getClientIp,
    clientAddress,
    normalizeIp,
    parseCookies,
    readCookie,
    buildCookie,
    siteCors,
    apiCors,
    corsErrorHandler,
    rateLimit,
    heavyRouteGuard,
    isScraperAgent,
    cacheControl,
    securityHeaders,
    isApiPath,
    requireSiteSession,
    requireSameOrigin,
    siteSessionStatus,
    sessionCookieFlags,
    sessionCookies,
    verifyTurnstileToken,
    SESSION_MAX_CLIENTS,
};
