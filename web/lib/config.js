// Environment, storage paths, game file paths and logging for the website.
// Every environment variable the site reads is read here.
const fs = require('fs');
const path = require('path');

try {
    // The repo root .env, shared with the bot and the API.
    require('dotenv').config({ path: path.join(__dirname, '..', '..', '.env') });
} catch {
    // dotenv is optional; production passes real environment variables.
}

const WEB_ROOT = path.join(__dirname, '..');
const REPO_ROOT = process.env.BOT_REPO_ROOT || path.join(WEB_ROOT, '..');

const STORAGE_ROOT = (process.env.STORAGE_VOL_PATH || '').trim();

// Game files and art (Gaijin's, never in git): $SREBOT_GAMEDATA_DIR or
// gamedata/ in the repo, the same place the bot reads them from. The SHARED_*
// variables override single paths.
const GAMEDATA_DIR = process.env.SREBOT_GAMEDATA_DIR || path.join(REPO_ROOT, 'gamedata');

const IS_PRODUCTION = process.env.NODE_ENV === 'production';
const PORT = process.env.SREBOT_WEB_PORT || 3001;
const SITE_URL = process.env.PRODUCTION_DOMAIN || 'https://sre.pawjob.us';

const config = {
    WEB_ROOT,
    REPO_ROOT,
    STORAGE_ROOT,
    IS_PRODUCTION,
    PORT,
    SITE_URL,
    IS_PRIMARY_WORKER: !process.env.NODE_APP_INSTANCE || process.env.NODE_APP_INSTANCE === '0',

    // Stats API (api/). The token is sent only when set; the API checks it
    // only when its own SREBOT_API_BEARER_TOKEN is set.
    API_BASE: process.env.EXTERNAL_API_URL || 'http://127.0.0.1:6000',
    API_BEARER_TOKEN: (process.env.SREBOT_API_BEARER_TOKEN || '').trim(),

    REPLAYS_ROOT: path.join(STORAGE_ROOT, 'REPLAYS'),
    SQUADRONS_DB_PATH: path.join(STORAGE_ROOT, 'squadrons.db'),
    SESSIONS_DB_PATH: path.join(STORAGE_ROOT, 'sessions.db'),
    USAGE_DB_PATH: path.join(STORAGE_ROOT, 'usage.db'),
    REQUEST_LOG_PATH: path.join(STORAGE_ROOT, 'requests.db'),
    GUILDS_REPORT_PATH: path.join(STORAGE_ROOT, 'SREBOT_GUILDS.txt'),
    SQUADRON_RECAP_CACHE_DIR: path.join(STORAGE_ROOT, 'RECAPS', 'squadrons'),
    PLAYER_RECAP_CACHE_DIR: path.join(STORAGE_ROOT, 'RECAPS', 'players'),
    SQ_BATTLES_DB_PATH: process.env.SQ_BATTLES_DB_PATH || undefined,
    SQB_EXPORT_INTERVAL_MINUTES: Number(process.env.SQB_EXPORT_INTERVAL_MINUTES || 0),

    // Python renderers in this repo (bot/render).
    PYTHON_BIN: process.env.PYTHON_BIN || 'python3',
    RECAP_SCRIPT: process.env.RECAP_SCRIPT || path.join(REPO_ROOT, 'bot', 'render', 'recap.py'),
    BOT_LOCALES_DIR: path.join(REPO_ROOT, 'bot', 'locales'),
    SEASONS_FILE: path.join(REPO_ROOT, 'data', 'seasons'),

    GAMEDATA_DIR,
    ICONS_DIR: process.env.SHARED_ICONS_DIR || path.join(GAMEDATA_DIR, 'ICONS'),
    FONTS_DIR: path.join(GAMEDATA_DIR, 'FONTS'),
    MAPS_DIR: process.env.SHARED_MAPS_DIR || path.join(GAMEDATA_DIR, 'MAPS'),
    MINIMAPS_DIR: process.env.SHARED_MINIMAPS_DIR || path.join(GAMEDATA_DIR, 'MAPS', 'MINIMAPS'),
    LEVEL_CATALOG_PATH: process.env.SHARED_LEVEL_CATALOG || path.join(GAMEDATA_DIR, 'level_catalog.json'),

    REPLAY_VIEWER_URL: process.env.REPLAY_VIEWER_URL || '',

    TURNSTILE_SECRET_KEY: process.env.TURNSTILE_SECRET_KEY || '',
    TURNSTILE_SITE_KEY: process.env.VITE_TURNSTILE_SITE_KEY || '',
    TURNSTILE_VERIFY_TIMEOUT_MS: Number(process.env.TURNSTILE_VERIFY_TIMEOUT_MS || 5000),
    SITE_SESSION_TTL_SECONDS: Number(process.env.SITE_SESSION_TTL_SECONDS || 12 * 60 * 60),

    // War Thunder sign-in (api.llamaz.dev). Host only, no module path.
    LLAMAZ_API_BASE: (process.env.LLAMAZ_API_BASE || 'https://api.llamaz.dev').trim().replace(/\/+$/, ''),
    LLAMAZ_API_KEY: (process.env.LLAMAZ_API_KEY || '').trim(),

    // Cloudflare edge ranges that may set CF-Connecting-IP (comma separated).
    CLOUDFLARE_IPS: process.env.CLOUDFLARE_IPS || '',

    BOT_NAME: 'Toothless SQB Bot',
    SUPPORT_URL: 'https://discord.gg/BCvkK8JhPe',
};

// Origins allowed for CORS and the same-origin checks.
const DEV_ORIGINS = [...new Set([
    'http://localhost:3000', 'http://localhost:3001',
    `http://localhost:${PORT}`, `http://127.0.0.1:${PORT}`,
])];
config.ALLOWED_ORIGINS = IS_PRODUCTION ? [SITE_URL] : DEV_ORIGINS;

// Production logs warnings and errors only.
const log = {
    info: (...args) => !IS_PRODUCTION && console.log(...args),
    warn: (...args) => console.warn(...args),
    error: (...args) => console.error(...args),
    debug: (...args) => !IS_PRODUCTION && console.log('[DEBUG]', ...args),
};

// A wrong BOT_REPO_ROOT, PYTHON_BIN or RECAP_SCRIPT only shows up when a
// render fails, so name it at startup. A bare PYTHON_BIN is looked up on PATH.
function onPath(bin) {
    return (process.env.PATH || '').split(path.delimiter).filter(Boolean)
        .some((dir) => fs.existsSync(path.join(dir, bin)));
}
function missingPaths(cfg) {
    const missing = [];
    if (!fs.existsSync(cfg.REPO_ROOT)) missing.push(`BOT_REPO_ROOT (${cfg.REPO_ROOT})`);
    const python = cfg.PYTHON_BIN;
    const pythonFound = python.includes('/') || python.includes(path.sep) ? fs.existsSync(python) : onPath(python);
    if (!pythonFound) missing.push(`PYTHON_BIN (${python})`);
    if (!fs.existsSync(cfg.RECAP_SCRIPT)) missing.push(`RECAP_SCRIPT (${cfg.RECAP_SCRIPT})`);
    return missing;
}
for (const item of missingPaths(config)) {
    log.error(`[CONFIG] ${item} does not exist: recap cards and replay canvases will fail`);
}

module.exports = { config, log, missingPaths };
