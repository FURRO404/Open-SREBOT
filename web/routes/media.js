// Images and render output: season recap cards and replay canvas JSON (both
// rendered by bot/render), vehicle and type icons, minimaps and map
// backgrounds (from the game files dir, see lib/config.js).
const crypto = require('crypto');
const fs = require('fs');
const fsp = require('fs/promises');
const os = require('os');
const path = require('path');
const { execFile } = require('child_process');
const express = require('express');
const seasons = require('../../api/shared/seasons');
const { config, log } = require('../lib/config');
const { getLang } = require('../lib/i18n');
const { apiCors } = require('../lib/security');

const router = express.Router();

// ── Season recap cards ──────────────────────────────────────────────────────

const RECAP_THEMES = new Set(['light', 'dark']);
const RECAP_LANGS = new Set(['cs', 'de', 'en', 'es', 'fr', 'it', 'pl', 'pt', 'ru', 'uk', 'zh-CN']);
const RECAP_TTL_MS = 24 * 60 * 60 * 1000; // in-progress season
const RECAP_RENDER_TIMEOUT_MS = 30_000;
const SEASON_NAME_RE = /^\d{4}-(I{1,3}|IV|VI{0,3}|IX|X)$/;
// Renders running at once, over both recap routes. Cached cards skip it.
const RECAP_RENDER_MAX = 3;
let recapRenders = 0;

// Part of the cache file name: changes when the renderer or its strings do.
function recapAssetVersion(lang) {
    const hash = crypto.createHash('sha1');
    hash.update('recap-translations-env-v3');
    for (const file of [
        config.RECAP_SCRIPT,
        path.join(config.BOT_LOCALES_DIR, 'en.json'),
        path.join(config.BOT_LOCALES_DIR, `${lang}.json`),
    ]) {
        hash.update(file);
        try {
            const stat = fs.statSync(file);
            hash.update(String(stat.mtimeMs));
            hash.update(String(stat.size));
        } catch {
            hash.update('missing');
        }
    }
    return hash.digest('hex').slice(0, 12);
}

function spawnRender({ mode, id, season, range, outPath, theme, lang }) {
    const args = [
        config.RECAP_SCRIPT,
        '--mode', mode,
        '--season', season,
        '--season-start', String(range.start),
        '--season-end', String(range.end),
        '--week-boundaries', seasons.getWeekBoundaries(season).join(','),
        '--theme', theme,
        '--lang', lang,
        '--out', outPath,
        mode === 'squadron' ? '--clan-id' : '--uid', String(id),
    ];
    return new Promise((resolve, reject) => {
        execFile(config.PYTHON_BIN, args, {
            cwd: config.REPO_ROOT,
            timeout: RECAP_RENDER_TIMEOUT_MS,
            maxBuffer: 2 * 1024 * 1024,
        }, (err, stdout, stderr) => {
            if (err) {
                err.stderr = stderr;
                return reject(err);
            }
            resolve();
        });
    });
}

// Serves the cached card, rendering it first when missing or stale. A card
// of a completed season counts only if rendered after the season ended.
async function sendRecap(req, res, { mode, id, cacheRoot, fileName }) {
    const t0 = Date.now();
    const season = req.params.season;
    if (!SEASON_NAME_RE.test(season)) return res.status(400).json({ error: 'invalid season format' });
    const range = seasons.getSeasonRange(season);
    if (!range) return res.status(400).json({ error: 'unknown season' });
    const theme = RECAP_THEMES.has(req.query.theme) ? req.query.theme : 'dark';
    const requested = getLang(req);
    const lang = RECAP_LANGS.has(requested) ? requested : 'en';
    const cacheDir = path.join(cacheRoot, season);
    const cachePath = path.join(cacheDir, `${id}-${theme}-${lang}-${recapAssetVersion(lang)}.png`);
    const label = `${mode}=${id} season=${season} theme=${theme} lang=${lang}`;

    let fromCache = false;
    try {
        const stat = await fsp.stat(cachePath);
        fromCache = range.status === 'completed'
            ? stat.mtimeMs > range.end * 1000
            : Date.now() - stat.mtimeMs < RECAP_TTL_MS;
    } catch { /* cache miss */ }

    if (!fromCache) {
        if (recapRenders >= RECAP_RENDER_MAX) {
            res.setHeader('Retry-After', '5');
            return res.status(503).json({ error: 'too many recaps rendering, try again shortly' });
        }
        recapRenders++;
        try {
            await fsp.mkdir(cacheDir, { recursive: true });
            await spawnRender({ mode, id, season, range, outPath: cachePath, theme, lang });
        } catch (err) {
            log.error(`(RECAP) render failed ${label}:`, err.message, '\nstderr:', err.stderr);
            fsp.unlink(cachePath + '.tmp').catch(() => {});
            return res.status(err.killed ? 504 : 500).json({ error: 'render failed' });
        } finally {
            recapRenders--;
        }
    }

    if (req.query.download === '1') {
        res.setHeader('Content-Disposition', `attachment; filename="${fileName}-${season}-${theme}-${lang}.png"`);
    }
    res.setHeader('Content-Type', 'image/png');
    res.setHeader('Cache-Control', range.status === 'completed' ? 'public, max-age=31536000' : 'public, max-age=86400');
    res.sendFile(cachePath, (err) => {
        if (err) log.error('(RECAP) sendFile error:', err);
        console.log(`(RECAP) ${label} result=${fromCache ? 'cache' : 'fresh'} ms=${Date.now() - t0}`);
    });
}

router.get('/squadron/:clan_id/recap/:season.png', (req, res) => {
    const clanId = parseInt(req.params.clan_id, 10);
    if (!Number.isInteger(clanId) || clanId <= 0) return res.status(400).json({ error: 'invalid clan_id' });
    sendRecap(req, res, { mode: 'squadron', id: clanId, cacheRoot: config.SQUADRON_RECAP_CACHE_DIR, fileName: String(clanId) });
});

router.get('/players/:uid/recap/:season.png', (req, res) => {
    const uid = req.params.uid;
    if (!/^\d+$/.test(uid)) return res.status(400).json({ error: 'invalid uid' });
    sendRecap(req, res, { mode: 'player', id: uid, cacheRoot: config.PLAYER_RECAP_CACHE_DIR, fileName: `player-${uid}` });
});

// ── Replay canvas JSON ──────────────────────────────────────────────────────
// Built on first request from the stored replay by bot.render.replay and
// kept next to it. Behind the site session like the other match routes: it
// holds the full player list, positions, kills and damage.

const CANVAS_RENDER_MAX = 3;
let canvasRenders = 0;

router.get('/api/match/:sessionId/replay-canvas', async (req, res) => {
    const { sessionId } = req.params;
    if (!/^[0-9a-fA-F]+$/.test(sessionId)) return res.status(400).json({ error: 'Invalid session ID format' });

    const sessionDir = path.join(config.REPLAYS_ROOT, 'SRE', sessionId.toLowerCase());
    const jsonPath = path.join(sessionDir, 'replay_canvas.json');
    const replayPath = path.join(sessionDir, 'replay_data.json.gz');
    const send = () => res.sendFile(jsonPath, {
        headers: { 'Content-Type': 'application/json', 'Cache-Control': 'public, max-age=86400' },
    });

    if (fs.existsSync(jsonPath)) return send();
    if (!fs.existsSync(replayPath)) return res.status(404).json({ available: false, reason: 'No replay data available' });
    if (canvasRenders >= CANVAS_RENDER_MAX) {
        return res.status(503).json({ available: false, reason: 'Too many replays processing — try again shortly' });
    }
    canvasRenders++;
    try {
        await new Promise((resolve, reject) => {
            execFile(config.PYTHON_BIN, ['-m', 'bot.render.replay', replayPath, jsonPath],
                { timeout: 30000, cwd: config.REPO_ROOT },
                (error, stdout, stderr) => {
                    if (!error) return resolve();
                    log.error('[ReplayCanvas] Generation stderr:', stderr);
                    reject(new Error(stderr || error.message));
                });
        });
        if (!fs.existsSync(jsonPath)) {
            return res.status(500).json({ available: false, reason: 'JSON generation produced no output' });
        }
        send();
    } catch (error) {
        log.error('[ReplayCanvas] Error generating JSON:', error);
        try { if (fs.existsSync(jsonPath)) fs.unlinkSync(jsonPath); } catch { /* ignore */ }
        res.status(500).json({ available: false, reason: 'Replay JSON generation failed' });
    } finally {
        canvasRenders--;
    }
});

// ── Icons ───────────────────────────────────────────────────────────────────

const IMAGE_HEADERS = { 'Cache-Control': 'public, max-age=604800', 'Access-Control-Allow-Origin': '*' };

// Vehicle name -> /ICONS/VEHICLES/<file>, under several spellings of the name.
router.get('/api/vehicle-icons', apiCors, async (req, res) => {
    let files;
    try {
        files = await fsp.readdir(path.join(config.ICONS_DIR, 'VEHICLES'));
    } catch {
        return res.json({ success: true, count: 0, mappings: {} });
    }
    const mappings = {};
    for (const file of files) {
        if (!file.endsWith('.png')) continue;
        const name = file.replace('.png', '');
        const bare = name.replace(/^[a-z]+_/, ''); // without the country prefix
        for (const key of [name, name.replace(/_/g, ' '), name.replace(/_/g, '-'),
            bare, bare.replace(/_/g, ' '), bare.replace(/_/g, '-')]) {
            if (key && key.length > 2) mappings[key.toLowerCase()] = `/ICONS/VEHICLES/${file}`;
        }
    }
    res.json({ success: true, count: files.length, mappings });
});

// Type and capture-point icons: ICONS/, then ICONS/FALLBACKS/, then ICONS/MINIS/.
router.get('/api/icons/type/:name', (req, res) => {
    const { name } = req.params;
    if (!/^[a-zA-Z0-9_-]+$/.test(name)) return res.status(400).json({ error: 'Invalid icon name' });
    for (const dir of ['', 'FALLBACKS', 'MINIS']) {
        const iconPath = path.join(config.ICONS_DIR, dir, name + '.png');
        if (fs.existsSync(iconPath)) {
            return res.sendFile(iconPath, { headers: { 'Content-Type': 'image/png', ...IMAGE_HEADERS } });
        }
    }
    res.status(404).json({ error: 'Icon not found' });
});

// ── Minimaps and map backgrounds ────────────────────────────────────────────

router.get('/api/match/minimap/:level', (req, res) => {
    const { level } = req.params;
    if (!/^[a-zA-Z0-9_]+$/.test(level)) return res.status(400).json({ error: 'Invalid level name' });
    const names = req.query.type === 'full'
        ? [level + '.png', level + '_map.png']
        : [level + '_tankmap.png', level + '.png', level + '_map.png'];
    const found = names.map((n) => path.join(config.MINIMAPS_DIR, n)).find((p) => fs.existsSync(p));
    if (!found) return res.status(404).json({ error: 'Minimap not found' });
    res.sendFile(found, { headers: { 'Content-Type': 'image/png', ...IMAGE_HEADERS } });
});

// The games database stores the display name ("Darwin Hill"), never the level
// key, so the art is found through the level catalog. A display name can name
// two levels ("Vietnam" is an air map and a tank map); every match here is a
// ground battle, so a level with tank missions wins the tie.
let levelNameIndex = null;
let levelNameIndexMtime = 0;

function normalizeMapName(raw) {
    return String(raw || '').replace(/^\s*\[[^\]]+\]\s*/, '').trim().toLowerCase();
}

/** {normalized display name: level key}, rebuilt when the catalog changes. */
function getLevelNameIndex() {
    let mtime = 0;
    try {
        mtime = fs.statSync(config.LEVEL_CATALOG_PATH).mtimeMs;
    } catch {
        return levelNameIndex || new Map();
    }
    if (levelNameIndex && mtime === levelNameIndexMtime) return levelNameIndex;
    try {
        const catalog = JSON.parse(fs.readFileSync(config.LEVEL_CATALOG_PATH, 'utf8'));
        const levels = catalog.levels || {};
        const score = (key) => {
            const counts = (levels[key] || {}).mission_counts || {};
            return (counts.tanks ? 2 : 0) + (key.startsWith('avg_') ? 1 : 0);
        };
        const index = new Map();
        for (const [name, keys] of Object.entries(catalog.by_localized_name || {})) {
            const best = [...keys].sort((a, b) => score(b) - score(a) || a.localeCompare(b))[0];
            if (best) index.set(normalizeMapName(name), best);
        }
        levelNameIndex = index;
        levelNameIndexMtime = mtime;
    } catch (error) {
        log.error('[Match Background] Level catalog unreadable:', error);
        return levelNameIndex || new Map();
    }
    return levelNameIndex;
}

// Art for a map name: the catalog's level first, then the ground level named
// after the map ("Japan" -> avg_japan, "Ardennes (Winter)" -> avg_ardennes_snow).
function findMapArt(name, key) {
    const keys = key ? [key] : [];
    const slug = String(name || '').toLowerCase().replace(/\([^)]*\)/g, '').replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '');
    if (slug) {
        const snow = /\((winter|snow)\)/i.test(name) ? '_snow' : '';
        keys.push('avg_' + slug + snow, slug + snow);
    }
    for (const k of keys) {
        if (!/^[a-zA-Z0-9_]+$/.test(k)) continue;
        for (const ext of ['.jpg', '.png']) {
            const file = path.join(config.MAPS_DIR, k + ext);
            if (fs.existsSync(file)) return { file, key: k };
        }
    }
    return null;
}

// Small webp copies of the map art for list rows (the originals are up to
// 5 MB), built on first use in the OS temp dir.
let sharp = null;
try { sharp = require('sharp'); } catch { /* optional */ }
const THUMB_DIR = path.join(os.tmpdir(), 'srebot-map-thumbs');
const thumbJobs = new Map();

async function mapThumb(file, key) {
    const out = path.join(THUMB_DIR, key + '.webp');
    if (fs.existsSync(out)) return out;
    if (!thumbJobs.has(out)) {
        thumbJobs.set(out, (async () => {
            await fsp.mkdir(THUMB_DIR, { recursive: true });
            const tmp = out + '.' + process.pid + '.tmp';
            await sharp(file).resize({ width: 640, withoutEnlargement: true }).webp({ quality: 62 }).toFile(tmp);
            await fsp.rename(tmp, out);
            return out;
        })().finally(() => thumbJobs.delete(out)));
    }
    return thumbJobs.get(out);
}

router.get('/api/match/background/:name', async (req, res) => {
    const key = getLevelNameIndex().get(normalizeMapName(req.params.name));
    if (req.query.thumb === '1') {
        const art = sharp && findMapArt(req.params.name, key);
        if (art) {
            try {
                return res.sendFile(await mapThumb(art.file, art.key), { headers: IMAGE_HEADERS });
            } catch (error) {
                log.error('[Match Background] Thumbnail failed:', error.message);
            }
        }
        // List rows would rather have no picture than the fallback art.
        return res.status(204).end();
    }
    // A level with no art gets the fallback, never another level's picture.
    const candidates = [];
    if (key && /^[a-zA-Z0-9_]+$/.test(key)) {
        candidates.push(path.join(config.MAPS_DIR, key + '.jpg'), path.join(config.MAPS_DIR, key + '.png'));
    }
    candidates.push(path.join(config.MAPS_DIR, 'FALLBACK.webp'));
    const found = candidates.find((p) => fs.existsSync(p));
    if (!found) return res.status(404).json({ error: 'Background not found' });
    res.sendFile(found, { headers: IMAGE_HEADERS });
});

module.exports = { router };
