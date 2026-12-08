// node --test test/
// The /api session gate with Turnstile on. Express routes match without case,
// so the gate must too.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');

process.env.STORAGE_VOL_PATH = fs.mkdtempSync(path.join(os.tmpdir(), 'srebot-web-security-'));
process.env.TURNSTILE_SECRET_KEY = 'test-secret';
process.env.EXTERNAL_API_URL = 'http://127.0.0.1:9';

const { app } = require('../app');

async function withServer(fn) {
    const server = app.listen(0);
    const base = `http://127.0.0.1:${server.address().port}`;
    try {
        return await fn(base);
    } finally {
        server.close();
    }
}

const API_CSP = "default-src 'none'; frame-ancestors 'none';";

test('/api needs the site session in any letter case', async () => {
    await withServer(async (base) => {
        for (const p of ['/api/seasons', '/API/seasons', '/Api/Seasons', '/aPi/leaderboard/squadrons', '/API/data/manifest']) {
            const res = await fetch(base + p);
            assert.strictEqual(res.status, 403, p);
            assert.deepStrictEqual(await res.json(), { error: 'Site session required' }, p);
            assert.strictEqual(res.headers.get('content-security-policy'), API_CSP, p);
        }
    });
});

test('the open /api paths stay open in any letter case', async () => {
    await withServer(async (base) => {
        for (const p of ['/api/turnstile/session', '/API/TURNSTILE/SESSION']) {
            assert.strictEqual((await fetch(base + p)).status, 200, p);
        }
    });
});

test('pages keep the page policy', async () => {
    await withServer(async (base) => {
        const res = await fetch(`${base}/terms`);
        assert.strictEqual(res.status, 200);
        assert.notStrictEqual(res.headers.get('content-security-policy'), API_CSP);
    });
});

test('one Turnstile pass shared by many addresses is revoked', async () => {
    const { sessionCookies, SESSION_MAX_CLIENTS } = require('../lib/security');
    const cookie = sessionCookies().map((c) => c.split(';')[0]).join('; ');
    await withServer(async (base) => {
        const get = (ip) => fetch(`${base}/api/turnstile/session`, { headers: { cookie, 'x-forwarded-for': ip } });
        const api = (ip) => fetch(`${base}/api/seasons`, { headers: { cookie, 'x-forwarded-for': ip } });
        assert.strictEqual((await get('9.9.9.1').then((r) => r.json())).verified, true);
        for (let i = 1; i <= SESSION_MAX_CLIENTS; i++) assert.strictEqual((await api(`9.9.9.${i}`)).status, 200, String(i));
        assert.strictEqual((await api('9.9.9.1')).status, 200);
        assert.strictEqual((await api('9.9.9.200')).status, 403);
        assert.strictEqual((await api('9.9.9.1')).status, 403);
        assert.strictEqual((await get('9.9.9.1').then((r) => r.json())).verified, false);
    });
});
