// node --test test/
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'srebot-web-test-'));
process.env.STORAGE_VOL_PATH = tmp;
process.env.TURNSTILE_SECRET_KEY = '';
process.env.EXTERNAL_API_URL = 'http://127.0.0.1:9'; // nothing listens there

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

const settle = () => new Promise((r) => setTimeout(r, 50));
const counts = (counter) => Object.fromEntries([...counter.pending].map(([k, v]) => [k, v.hits]));

test('pages are counted by route pattern as kind page', async () => {
    usage.page.pending.clear();
    usage.web.pending.clear();
    await withServer(async (base) => {
        assert.strictEqual((await fetch(`${base}/terms`)).status, 200);
        assert.strictEqual((await fetch(`${base}/terms?lang=de`)).status, 200);
        assert.strictEqual((await fetch(`${base}/games/abc123`)).status, 200);
        assert.strictEqual((await fetch(`${base}/games/not-hex`)).status, 400);
        assert.strictEqual((await fetch(`${base}/no-such-page`)).status, 404);
        assert.strictEqual((await fetch(`${base}/api/seasons`)).status, 200);
        await settle();
    });
    assert.deepStrictEqual(counts(usage.page), { 'GET /terms': 2, 'GET /games/:sessionId': 2 });
    assert.deepStrictEqual(counts(usage.web), { 'GET /api/seasons': 1 });
});

test('the counts land in usage.db next to the API rows', async () => {
    usage.page.pending.clear();
    usage.page.hit('GET /docs', 1_000_000);
    await usage.page.flush();
    const sqlite3 = require('sqlite3');
    const rows = await new Promise((resolve, reject) => {
        const db = new sqlite3.Database(path.join(tmp, 'usage.db'), sqlite3.OPEN_READONLY, (err) => {
            if (err) return reject(err);
            db.all('SELECT kind, name, hits FROM usage', (e, r) => { db.close(); if (e) reject(e); else resolve(r); });
        });
    });
    assert.deepStrictEqual(rows, [{ kind: 'page', name: 'GET /docs', hits: 1 }]);
});

test('search terms are counted only when the search succeeds', async () => {
    const http = require('http');
    const { normalizeTerm } = require('../../api/shared/usage');
    usage.search.pending.clear();
    // Search routes answer 503 here (no stats API): nothing is counted.
    await withServer(async (base) => {
        assert.strictEqual((await fetch(`${base}/api/players/search?q=Tooth`)).status, 503);
        await settle();
    });
    assert.strictEqual(usage.search.pending.size, 0);
    // With an API that answers, the terms are counted.
    const api = http.createServer((req, res) => { res.setHeader('content-type', 'application/json'); res.end('{"results":[]}'); });
    await new Promise((r) => api.listen(0, r));
    const { config } = require('../lib/config');
    const oldBase = config.API_BASE;
    config.API_BASE = `http://127.0.0.1:${api.address().port}`;
    try {
        await withServer(async (base) => {
            for (const p of ['/api/players/search?q=%20Tooth%20', '/api/players/search?q=ab', '/api/players/search?uids=1,2',
                '/api/search/TOOTH', '/api/games/search?player=Abc&squadron=SRE&map=avg_x&limit=100']) {
                assert.strictEqual((await fetch(base + p)).status, 200, p);
            }
            await settle();
        });
    } finally {
        config.API_BASE = oldBase;
        api.close();
    }
    assert.deepStrictEqual(counts(usage.search), {
        'player\ttooth': 2, 'game-player\tabc': 1, 'game-squadron\tsre': 1, 'game-map\tavg_x': 1,
    });
    assert.strictEqual(normalizeTerm('x'.repeat(100)).length, 64);
    usage.search.pending.clear();
});

test('an unreachable stats API gives the fallback body', async () => {
    await withServer(async (base) => {
        const res = await fetch(`${base}/api/leaderboard/squadrons`);
        assert.strictEqual(res.status, 503);
        const body = await res.json();
        assert.deepStrictEqual(body.squadrons, []);
    });
});

test('removed routes are gone', async () => {
    await withServer(async (base) => {
        for (const p of ['/api/invite', '/api/bot-health', '/api/cache-stats', '/api/admin', '/MAPS/x.jpg']) {
            assert.strictEqual((await fetch(`${base}${p}`)).status, 404, p);
        }
        assert.strictEqual((await fetch(`${base}/api/match/abc/video`)).status, 404);
    });
});

test('the season file is served at its old URL', async () => {
    await withServer(async (base) => {
        const res = await fetch(`${base}/constants/seasons`);
        assert.strictEqual(res.status, 200);
        assert.match(await res.text(), /^\s*\d{4}-[IVX]+\s*$/m);
    });
});
