// node --test test/
// The symbol font route, the download limit and the recap render cap, over a
// temporary storage volume and game files dir.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'srebot-web-limits-'));
const storage = path.join(tmp, 'storage');
const gamedata = path.join(tmp, 'gamedata');
fs.mkdirSync(path.join(gamedata, 'FONTS'), { recursive: true });
fs.writeFileSync(path.join(gamedata, 'FONTS', 'symbols_skyquake.ttf'), 'symbol font');
fs.writeFileSync(path.join(gamedata, 'FONTS', 'arial_unicode_ms.otf'), 'other font');

const exportDir = path.join(storage, 'EXPORT', 'SQB');
fs.mkdirSync(path.join(exportDir, 'month'), { recursive: true });
fs.writeFileSync(path.join(exportDir, 'month', '2026-01.ndjson.gz'), Buffer.alloc(256 * 1024));
fs.writeFileSync(path.join(exportDir, 'manifest.json'), JSON.stringify({
    schema: 1,
    periods: { month: { '2026-01': { file: 'month/2026-01.ndjson.gz', start: 1767225600, end: 1769903999 } }, season: {} },
}));

// A renderer that takes a while and then fails.
const fakePython = path.join(tmp, 'fake-python');
fs.writeFileSync(fakePython, '#!/bin/sh\nsleep 1\nexit 1\n', { mode: 0o755 });

process.env.STORAGE_VOL_PATH = storage;
process.env.SREBOT_GAMEDATA_DIR = gamedata;
process.env.PYTHON_BIN = fakePython;
process.env.TURNSTILE_SECRET_KEY = '';
process.env.EXTERNAL_API_URL = 'http://127.0.0.1:9';

const { app, usage } = require('../app');

async function withServer(fn) {
    const server = app.listen(0);
    const base = `http://127.0.0.1:${server.address().port}`;
    try {
        return await fn(base);
    } finally {
        server.close();
    }
}

// Each test its own client, so the per-client limits do not mix.
const as = (ip) => ({ headers: { 'x-forwarded-for': ip, accept: 'application/json' } });

test('only the symbol font is served from the fonts dir', async () => {
    await withServer(async (base) => {
        for (const p of ['/Fonts/symbols_skyquake.ttf', '/fonts/symbols_skyquake.ttf']) {
            const res = await fetch(base + p);
            assert.strictEqual(res.status, 200, p);
            assert.strictEqual(res.headers.get('content-type'), 'font/ttf');
            assert.strictEqual(await res.text(), 'symbol font');
        }
        for (const p of ['/Fonts/arial_unicode_ms.otf', '/fonts/arial_unicode_ms.otf', '/fonts/', '/fonts/../app.js']) {
            assert.strictEqual((await fetch(base + p)).status, 404, p);
        }
    });
});

test('a download that sends nothing does not use up the limit', async () => {
    usage.download.pending.clear();
    await withServer(async (base) => {
        for (let i = 0; i < 8; i++) {
            const res = await fetch(`${base}/api/data/download?kind=month&from=2025-01&to=2025-01`, as('10.0.0.1'));
            assert.strictEqual(res.status, 404);
        }
        const res = await fetch(`${base}/api/data/download?kind=month&from=2026-01&to=2026-01`, as('10.0.0.1'));
        assert.strictEqual(res.status, 200);
        await res.arrayBuffer();
        await new Promise((r) => setTimeout(r, 50));
    });
    // Only the served download is counted, by kind and period.
    assert.deepStrictEqual([...usage.download.pending].map(([k, v]) => [k, v.hits]), [['month 2026-01..2026-01', 1]]);
});

test('parallel downloads cannot pass the limit', async (t) => {
    // Slow file opens widen the window between the check and the send.
    const fsp = require('fs/promises');
    const open = fsp.open;
    t.after(() => { fsp.open = open; });
    fsp.open = async (...args) => {
        await new Promise((r) => setTimeout(r, 50));
        return open(...args);
    };
    await withServer(async (base) => {
        const url = `${base}/api/data/download?kind=month&from=2026-01&to=2026-01`;
        const results = await Promise.all(Array.from({ length: 12 }, async () => {
            const res = await fetch(url, as('10.0.0.2'));
            await res.arrayBuffer();
            return res.status;
        }));
        const ok = results.filter((s) => s === 200).length;
        assert.ok(ok >= 1 && ok <= 6, `downloads served: ${ok}`);
        assert.strictEqual(results.filter((s) => s === 429).length, 12 - ok);
    });
});

test('recap renders are capped across both recap routes', async () => {
    await withServer(async (base) => {
        const urls = [
            ...Array.from({ length: 3 }, (_, i) => `${base}/players/${100 + i}/recap/2026-I.png`),
            ...Array.from({ length: 3 }, (_, i) => `${base}/squadron/${200 + i}/recap/2026-I.png`),
        ];
        const results = await Promise.all(urls.map(async (u) => (await fetch(u)).status));
        assert.strictEqual(results.filter((s) => s === 500).length, 3, String(results));
        assert.strictEqual(results.filter((s) => s === 503).length, 3, String(results));
        // The slots come back once the renders end.
        assert.strictEqual((await fetch(urls[0])).status, 500);
    });
});
