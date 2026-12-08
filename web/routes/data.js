// SQB data exports. The files are built ahead of time by
// scripts/build-sqb-exports.js (see docs/data-exports.md); these routes only
// read the manifest and stream the cached files.
const fsp = require('fs/promises');
const path = require('path');
const { pipeline } = require('stream/promises');
const express = require('express');
const sqbExport = require('../lib/sqb-export');
const { config, log } = require('../lib/config');
const { apiCors, getClientIp } = require('../lib/security');
const { markPage } = require('./pages');
const { usage } = require('../lib/usage');

const router = express.Router();

const DATA_ERRORS = {
    'bad-kind': 400, 'bad-range': 400, 'bad-order': 400, 'too-many': 400, 'not-available': 404,
};
const DATA_ERROR_CODES = new Set([...Object.keys(DATA_ERRORS), 'rate-limited', 'unavailable']);

router.get('/data', markPage, (req, res) => {
    const manifest = sqbExport.loadManifest(config.STORAGE_ROOT);
    res.render('data', {
        botName: config.BOT_NAME,
        months: sqbExport.listAvailable(manifest, 'month'),
        seasons: sqbExport.listAvailable(manifest, 'season'),
        updatedAt: manifest && manifest.updated_at ? manifest.updated_at : null,
        maxParts: sqbExport.MAX_RANGE_PARTS,
        dataError: DATA_ERROR_CODES.has(req.query.error) ? req.query.error : null,
    });
});

router.get('/api/data/manifest', apiCors, (req, res) => {
    const manifest = sqbExport.loadManifest(config.STORAGE_ROOT);
    if (!manifest) return res.status(404).json({ error: 'No exports built yet' });
    const strip = (list) => list.map(({ file, ...rest }) => ({ ...rest, file: path.posix.basename(file) }));
    res.set('Cache-Control', 'no-cache');
    res.json({
        schema: manifest.schema,
        updated_at: manifest.updated_at || null,
        month: strip(sqbExport.listAvailable(manifest, 'month')),
        season: strip(sqbExport.listAvailable(manifest, 'season')),
    });
});

// Downloads are heavy, so they get their own limit on top of the global one:
// DOWNLOAD_MAX per client per DOWNLOAD_WINDOW_MS, and two at a time.
const DOWNLOAD_MAX = 6;
const DOWNLOAD_WINDOW_MS = 10 * 60 * 1000;
const DOWNLOAD_CONCURRENT = 2;
const downloadHits = new Map();
setInterval(() => {
    const now = Date.now();
    for (const [ip, entry] of downloadHits) {
        if (entry.active === 0 && now > entry.resetAt) downloadHits.delete(ip);
    }
}, 5 * 60 * 1000).unref();

router.get('/api/data/download', apiCors, async (req, res) => {
    const ip = getClientIp(req) || 'unknown';
    const now = Date.now();
    let hit = downloadHits.get(ip);
    if (!hit) {
        hit = { count: 0, active: 0, resetAt: now + DOWNLOAD_WINDOW_MS };
        downloadHits.set(ip, hit);
    } else if (now > hit.resetAt) {
        // Reset in place so running downloads still release this entry.
        hit.count = 0;
        hit.resetAt = now + DOWNLOAD_WINDOW_MS;
    }
    // The /data form is a plain navigation: send a browser back to the page
    // with the error code, and give other clients JSON.
    const fail = (status, code) => {
        if (req.accepts(['json', 'html']) === 'html') return res.redirect(303, `/data?error=${code}`);
        return res.status(status).json({ error: code });
    };
    if (hit.count >= DOWNLOAD_MAX || hit.active >= DOWNLOAD_CONCURRENT) {
        res.set('Retry-After', String(Math.max(1, Math.ceil((hit.resetAt - now) / 1000))));
        return fail(429, 'rate-limited');
    }
    // Take the slot before the first await, so parallel requests see it.
    // A request that sends no file gives it back.
    hit.count += 1;
    hit.active += 1;
    const release = () => {
        hit.count -= 1;
        hit.active -= 1;
    };

    const { kind, from, to } = req.query;
    const range = sqbExport.resolveRange(sqbExport.loadManifest(config.STORAGE_ROOT), kind, from, to);
    if (range.error) {
        release();
        return fail(DATA_ERRORS[range.error] || 400, range.error);
    }

    // Open every part before sending headers. The builder replaces files by
    // rename, so an open handle keeps the bytes that Content-Length counts.
    const handles = [];
    let total = 0;
    try {
        for (const part of range.parts) {
            const full = sqbExport.partPath(config.STORAGE_ROOT, part);
            if (!full) throw new Error(`Bad export path for ${part.key}`);
            const fh = await fsp.open(full, 'r');
            handles.push(fh);
            total += (await fh.stat()).size;
        }
    } catch (err) {
        await Promise.all(handles.map(fh => fh.close().catch(() => {})));
        release();
        log.error('[DATA] export file unavailable', err.message);
        return fail(503, 'unavailable');
    }

    const name = `sqb-${kind}-${from}${from === to ? '' : `_${to}`}.ndjson.gz`;
    res.status(200);
    res.set({
        'Content-Type': 'application/gzip',
        'Content-Length': String(total),
        'Content-Disposition': `attachment; filename="${name}"`,
        'Cache-Control': 'private, no-store',
    });
    try {
        if (req.method === 'HEAD') return res.end();
        for (const fh of handles) {
            await pipeline(fh.createReadStream({ autoClose: false, start: 0 }), res, { end: false });
        }
        res.end();
        usage.download.hit(`${kind} ${from}..${to}`);
    } catch (err) {
        if (err.code !== 'ERR_STREAM_PREMATURE_CLOSE') log.warn('[DATA] download stream failed', err.message);
        res.destroy();
    } finally {
        hit.active -= 1;
        await Promise.all(handles.map(fh => fh.close().catch(() => {})));
    }
});

module.exports = { router };
