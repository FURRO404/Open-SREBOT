// Builds the website's Express app (importable for tests); server.js starts it.
const path = require('path');
const compression = require('compression');
const express = require('express');
const { config, log } = require('./lib/config');
const i18n = require('./lib/i18n');
const security = require('./lib/security');
const auth = require('./lib/auth');
const { openSquadronsDb } = require('./lib/upstream');
const { usage } = require('./lib/usage');
const { RequestLog, logRequests } = require('./lib/request-log');

if (!config.STORAGE_ROOT) throw new Error('STORAGE_VOL_PATH must be set');

function countUsage(req, res, next) {
    res.on('finish', () => {
        if (!req.route) return;
        usage[req.usageKind === 'page' ? 'page' : 'web'].hit(`${req.method} ${req.baseUrl}${req.route.path}`);
    });
    next();
}

const requestLog = new RequestLog(config.REQUEST_LOG_PATH, { log });

auth.openSessionsDb();
openSquadronsDb();

const app = express();
app.set('view engine', 'ejs');
app.set('views', path.join(__dirname, 'views'));
// JSON for a <script> block. Escapes "<" so a nick such as "</script>"
// cannot close the block.
app.locals.safeJson = (value) => JSON.stringify(value === undefined ? null : value)
    .replace(/</g, '\\u003c')
    .replace(/\u2028/g, '\\u2028')
    .replace(/\u2029/g, '\\u2029');

app.use(compression({
    level: 6,
    threshold: 1024,
    filter: (req, res) => !req.headers['x-no-compression'] && compression.filter(req, res),
}));
app.use(security.siteCors);
app.use(express.json({ limit: '10mb' }));
app.use(express.urlencoded({ extended: true, limit: '10mb' }));
app.use(countUsage);

// ── Static files ────────────────────────────────────────────────────────────

app.use(express.static(path.join(__dirname, 'public'), {
    etag: true,
    lastModified: true,
    setHeaders: (res, filePath) => {
        if (/\.(ttf|woff|woff2)$/.test(filePath)) {
            res.setHeader('Cache-Control', 'public, max-age=31536000, immutable');
        } else if (/\.(jpg|jpeg|png|gif|webp|svg|ico)$/.test(filePath)) {
            res.setHeader('Cache-Control', 'public, max-age=604800, stale-while-revalidate=86400');
        } else if (/\.(css|js)$/.test(filePath)) {
            // Not all of them carry a ?v= version, so a short fresh time.
            res.setHeader('Cache-Control', 'public, max-age=3600, stale-while-revalidate=86400');
        } else if (filePath.endsWith('.html')) {
            res.setHeader('Cache-Control', 'no-cache, must-revalidate');
        }
    },
}));

// The game symbol font and icons, from the game files dir (not in git).
// Only the symbol font: the dir also holds fonts that may not be shared.
// Routes match without case, so /Fonts/... (what the pages use) works too.
const SYMBOL_FONT = 'symbols_skyquake.ttf';
app.get(`/fonts/${SYMBOL_FONT}`, (req, res) => {
    res.sendFile(path.join(config.FONTS_DIR, SYMBOL_FONT), {
        headers: {
            'Content-Type': 'font/ttf',
            'Cache-Control': 'public, max-age=31536000',
            'Access-Control-Allow-Origin': '*',
        },
    }, (err) => {
        if (err && !res.headersSent) res.status(err.status || 404).end();
    });
});
app.use('/ICONS', express.static(config.ICONS_DIR, { maxAge: '7d' }));
// The season schedule, read by public/js/seasons-filter.js.
app.get('/constants/seasons', (req, res) => res.sendFile(config.SEASONS_FILE));

// ── Guards, session, strings ────────────────────────────────────────────────

// After the static files, so only page and API requests are logged, and
// before the guards, so blocked requests are logged too.
app.use(logRequests(requestLog, app, security));
app.use(security.cacheControl);
app.use(security.rateLimit);
app.use(security.securityHeaders);
app.use(security.heavyRouteGuard);
app.use(security.requireSiteSession);
app.use(security.corsErrorHandler);
app.use(auth.sessionMiddleware);
app.use(i18n.middleware);

// ── Routes ──────────────────────────────────────────────────────────────────

app.use(require('./routes/auth').router);
app.use(require('./routes/pages').router);
app.use(require('./routes/data').router);
app.use(require('./routes/api').router);
app.use(require('./routes/media').router);

app.use((req, res) => {
    res.status(404).render('404', { botName: config.BOT_NAME });
});

app.use((err, req, res, next) => { // eslint-disable-line no-unused-vars
    log.error(err.stack);
    res.status(500).json({ error: 'Something went wrong!' });
});

module.exports = { app, usage, requestLog };
