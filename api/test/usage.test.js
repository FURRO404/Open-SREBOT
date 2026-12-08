// cd api && node --test test/
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const sqlite3 = require('sqlite3');

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'srebot-api-test-'));
process.env.STORAGE_VOL_PATH = tmp;
process.env.SREBOT_API_BEARER_TOKEN = '';

const { UsageCounter, TermCounter } = require('../shared/usage');

function rows(file) {
    return new Promise((resolve, reject) => {
        const db = new sqlite3.Database(file, sqlite3.OPEN_READONLY, (err) => {
            if (err) return reject(err);
            db.all('SELECT kind, name, hits, first_used, last_used FROM usage ORDER BY kind, name', (e, r) => {
                db.close();
                if (e) reject(e); else resolve(r);
            });
        });
    });
}

function createEmptyDb(file) {
    return new Promise((resolve, reject) => {
        const db = new sqlite3.Database(file, (err) => {
            if (err) return reject(err);
            db.run('CREATE TABLE IF NOT EXISTS placeholder (x)', () => db.close(resolve));
        });
    });
}

function termRows(file) {
    return new Promise((resolve, reject) => {
        const db = new sqlite3.Database(file, sqlite3.OPEN_READONLY, (err) => {
            if (err) return reject(err);
            db.all('SELECT kind, term, hits FROM search_terms ORDER BY kind, term', (e, r) => {
                db.close();
                if (e) reject(e); else resolve(r);
            });
        });
    });
}

test('search terms: normalized, typing runs collapse, short ones dropped', async () => {
    const file = path.join(tmp, 'terms.db');
    const now = Date.now();
    const c = new TermCounter(file, { typed: ['player'] });
    c.hit('player', 'to', now); // too short
    c.hit('player', ' TOO ', now);
    c.hit('player', 'toot', now + 400);
    c.hit('player', 'Toothless', now + 900);
    c.hit('player', 'zebra', now + 900);
    c.hit('game-player', 'abc', now);
    c.hit('game-player', 'abcd', now + 1000); // not a typed kind: both kept
    await c.flush();
    c.hit('player', 'toothless', now + 60_000);
    await c.flush();
    assert.deepStrictEqual(await termRows(file), [
        { kind: 'game-player', term: 'abc', hits: 1 },
        { kind: 'game-player', term: 'abcd', hits: 1 },
        { kind: 'player', term: 'toothless', hits: 2 },
        { kind: 'player', term: 'zebra', hits: 1 },
    ]);
});

test('search terms: capped rows and pending, old rows purged', async () => {
    const file = path.join(tmp, 'terms-cap.db');
    const now = Date.now();
    const c = new TermCounter(file, { maxRows: 2, maxPending: 3 });
    c.hit('game-map', 'old', now - 31 * 86400 * 1000);
    await c.flush();
    assert.strictEqual((await termRows(file)).length, 1);
    for (const t of ['aaa', 'bbb', 'ccc', 'ddd']) c.hit('game-map', t, now);
    assert.strictEqual(c.pending.size, 3);
    await c.flush(); // purges `old`, then only two new rows fit
    assert.deepStrictEqual((await termRows(file)).map((r) => r.term), ['aaa', 'bbb']);
    c.hit('game-map', 'aaa', now);
    c.hit('game-map', 'eee', now);
    await c.flush(); // known terms still count
    assert.deepStrictEqual(await termRows(file), [
        { kind: 'game-map', term: 'aaa', hits: 2 },
        { kind: 'game-map', term: 'bbb', hits: 1 },
    ]);
});

test('hits are batched and written on flush', async () => {
    const file = path.join(tmp, 'batch.db');
    const c = new UsageCounter(file, 'route');
    c.hit('GET /api/maps', 100_000);
    c.hit('GET /api/maps', 105_000);
    c.hit('GET /health', 101_000);
    assert.strictEqual(fs.existsSync(file), false, 'hit() must not touch the disk');
    assert.strictEqual(await c.flush(), 2);
    assert.deepStrictEqual(await rows(file), [
        { kind: 'route', name: 'GET /api/maps', hits: 2, first_used: 100, last_used: 105 },
        { kind: 'route', name: 'GET /health', hits: 1, first_used: 101, last_used: 101 },
    ]);
    c.hit('GET /api/maps', 90_000);
    await c.flush();
    const maps = (await rows(file)).find((r) => r.name === 'GET /api/maps');
    assert.deepStrictEqual([maps.hits, maps.first_used, maps.last_used], [3, 90, 105]);
});

test('a failed flush keeps the hits', async () => {
    const c = new UsageCounter(path.join(tmp, 'no-such-dir', 'usage.db'), 'route');
    c.hit('GET /api/live', 1000);
    assert.strictEqual(await c.flush(), 0);
    assert.strictEqual(c.pending.get('GET /api/live').hits, 1);
    c.file = path.join(tmp, 'retry.db');
    assert.strictEqual(await c.flush(), 1);
});

test('the app counts route patterns, not URLs', async () => {
    await createEmptyDb(path.join(tmp, 'sq_battles.db'));
    const { app, usage } = require('../app');
    const server = app.listen(0);
    const port = server.address().port;
    try {
        await fetch(`http://127.0.0.1:${port}/health`);
        await fetch(`http://127.0.0.1:${port}/api/info`);
        await fetch(`http://127.0.0.1:${port}/api/info?x=1`);
        await fetch(`http://127.0.0.1:${port}/api/no-such-route`);
        await new Promise((r) => setTimeout(r, 50));
        const counted = Object.fromEntries([...usage.pending].map(([k, v]) => [k, v.hits]));
        assert.deepStrictEqual(counted, { 'GET /health': 1, 'GET /api/info': 2 });
        await usage.flush();
        const stored = await rows(path.join(tmp, 'usage.db'));
        assert.deepStrictEqual(stored.map((r) => [r.kind, r.name, r.hits]),
            [['route', 'GET /api/info', 2], ['route', 'GET /health', 1]]);
    } finally {
        server.close();
    }
});

test('a mounted router reports its full path', async () => {
    const { app, usage } = require('../app');
    const server = app.listen(0);
    const port = server.address().port;
    try {
        usage.pending.clear();
        await fetch(`http://127.0.0.1:${port}/api/seasons`);
        await new Promise((r) => setTimeout(r, 50));
        assert.deepStrictEqual([...usage.pending.keys()], ['GET /api/seasons']);
    } finally {
        server.close();
        usage.pending.clear();
    }
});

test('the bearer token is checked when set', async () => {
    const appPath = require.resolve('../app');
    const corePath = require.resolve('../lib/core');
    delete require.cache[appPath];
    delete require.cache[corePath];
    process.env.SREBOT_API_BEARER_TOKEN = 'secret-token';
    try {
        const { app } = require('../app');
        const server = app.listen(0);
        const base = `http://127.0.0.1:${server.address().port}`;
        try {
            assert.strictEqual((await fetch(`${base}/api/info`)).status, 401);
            assert.strictEqual((await fetch(`${base}/api/info`, { headers: { authorization: 'Bearer wrong' } })).status, 401);
            assert.strictEqual((await fetch(`${base}/api/info`, { headers: { authorization: 'Bearer secret-token' } })).status, 200);
            assert.strictEqual((await fetch(`${base}/health`)).status, 200);
        } finally {
            server.close();
        }
    } finally {
        process.env.SREBOT_API_BEARER_TOKEN = '';
        delete require.cache[appPath];
        delete require.cache[corePath];
    }
});
