// node --test test/
// The request log: page and API requests only, blocked ones too, route
// patterns instead of URLs, a hashed address, caps and the 14-day purge.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const sqlite3 = require('sqlite3');

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'srebot-web-reqlog-'));
process.env.STORAGE_VOL_PATH = tmp;
process.env.TURNSTILE_SECRET_KEY = 'test-secret';
process.env.EXTERNAL_API_URL = 'http://127.0.0.1:9';

const { app, requestLog } = require('../app');
const { RequestLog } = require('../lib/request-log');
const security = require('../lib/security');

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

function rows(file) {
    return new Promise((resolve, reject) => {
        const db = new sqlite3.Database(file, sqlite3.OPEN_READONLY, (err) => {
            if (err) return reject(err);
            db.all('SELECT * FROM requests ORDER BY id', (e, r) => { db.close(); if (e) reject(e); else resolve(r); });
        });
    });
}

test('pages and API requests are logged by pattern, blocked ones too; static files are not', async () => {
    requestLog.pending.length = 0;
    await withServer(async (base) => {
        const ua = { headers: { 'user-agent': `Mozilla/5.0 ${'x'.repeat(500)}` } };
        assert.strictEqual((await fetch(`${base}/terms`, ua)).status, 200);
        assert.strictEqual((await fetch(`${base}/games/abc123?player=Someone`)).status, 200);
        assert.strictEqual((await fetch(`${base}/api/player/123456`)).status, 403);
        assert.strictEqual((await fetch(`${base}/robots.txt`)).status, 200);
        assert.strictEqual((await fetch(`${base}/wp-login.php`)).status, 404);
        await settle();
    });
    const logged = requestLog.pending.map((r) => [r[2], r[3], r[4]]).sort();
    assert.deepStrictEqual(logged, [
        ['api', 'GET /api/player/:uid', 403],
        ['other', 'GET (none)', 404],
        ['page', 'GET /games/:sessionId', 200],
        ['page', 'GET /terms', 200],
    ]);
    const first = requestLog.pending.find((r) => r[3] === 'GET /terms');
    assert.strictEqual(first[5].length, 200);
    assert.match(first[6], /^[0-9a-f]{16}$/);
    assert.ok(!JSON.stringify(requestLog.pending).includes('127.0.0.1'));
    assert.ok(!JSON.stringify(requestLog.pending).includes('Someone'));
    assert.deepStrictEqual([first[7], first[8], first[9]], [0, 0, 0]);
    await requestLog.flush();
    const stored = await rows(path.join(tmp, 'requests.db'));
    assert.strictEqual(stored.length, 4);
    await requestLog.stop();
});

test('valid session cookies are recorded', async () => {
    requestLog.pending.length = 0;
    const cookie = security.sessionCookies().map((c) => c.split(';')[0]).join('; ');
    await withServer(async (base) => {
        await fetch(`${base}/terms`, { headers: { cookie } });
        await settle();
    });
    const [row] = requestLog.pending;
    assert.deepStrictEqual([row[7], row[8]], [1, 1]);
    requestLog.pending.length = 0;
});

test('the client hash is stable within a day and changes with the day', () => {
    const log = new RequestLog(path.join(tmp, 'x.db'));
    const day1 = Date.UTC(2026, 0, 1, 5);
    const a = log.hashClient('1.2.3.4', day1);
    assert.strictEqual(log.hashClient('1.2.3.4', day1 + 3600_000), a);
    assert.notStrictEqual(log.hashClient('1.2.3.5', day1), a);
    assert.notStrictEqual(log.hashClient('1.2.3.4', day1 + 86400_000), a);
});

test('old rows are purged, rows and the pending list are capped', async () => {
    const file = path.join(tmp, 'caps.db');
    const log = new RequestLog(file, { maxRows: 5, maxPending: 8 });
    const now = Date.now();
    log.hit({ kind: 'page', route: 'GET /', status: 200, ua: 'old', ip: '1.1.1.1' }, now - 15 * 86400_000);
    for (let i = 0; i < 10; i++) log.hit({ kind: 'api', route: 'GET /api/x', status: 200, ua: `ua${i}`, ip: '1.1.1.1' }, now);
    assert.strictEqual(log.pending.length, 8);
    assert.strictEqual(log.dropped, 3);
    assert.strictEqual(await log.flush(), 8);
    const stored = await rows(file);
    assert.deepStrictEqual(stored.map((r) => r.ua), ['ua2', 'ua3', 'ua4', 'ua5', 'ua6']);
    await log.stop();
});

test('a broken database never throws into the caller', async () => {
    const log = new RequestLog(path.join(tmp, 'no-such-dir', 'r.db'));
    log.hit({ kind: 'page', route: 'GET /', status: 200, ua: null, ip: undefined });
    assert.strictEqual(await log.flush(), 0);
    assert.doesNotThrow(() => log.hit(null));
});

test('clientAddress trusts CF-Connecting-IP only from Cloudflare', () => {
    const req = (socket, headers) => ({ socket: { remoteAddress: socket }, headers });
    assert.deepStrictEqual(security.clientAddress(req('172.18.0.5', { 'x-forwarded-for': '162.158.1.1', 'cf-connecting-ip': '9.9.9.9' })),
        { ip: '9.9.9.9', viaCloudflare: true });
    assert.deepStrictEqual(security.clientAddress(req('172.18.0.5', { 'x-forwarded-for': '5.6.7.8', 'cf-connecting-ip': '9.9.9.9' })),
        { ip: '5.6.7.8', viaCloudflare: false });
    assert.deepStrictEqual(security.clientAddress(req('8.8.8.8', { 'cf-connecting-ip': '9.9.9.9' })),
        { ip: '8.8.8.8', viaCloudflare: false });
});
