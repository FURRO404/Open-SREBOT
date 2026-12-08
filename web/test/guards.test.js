// node --test test/
// Heavy-route limits, the scraper agent check, Cache-Control and robots.txt.
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const os = require('os');
const path = require('path');

process.env.STORAGE_VOL_PATH = fs.mkdtempSync(path.join(os.tmpdir(), 'srebot-web-guards-'));
process.env.TURNSTILE_SECRET_KEY = '';
process.env.EXTERNAL_API_URL = 'http://127.0.0.1:9';

const { app } = require('../app');
const { isScraperAgent } = require('../lib/security');

async function withServer(fn) {
    const server = app.listen(0);
    const base = `http://127.0.0.1:${server.address().port}`;
    try {
        return await fn(base);
    } finally {
        server.close();
    }
}

const BROWSER = { 'user-agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36' };

test('scraper agents are told apart from browsers and link previews', () => {
    for (const ua of ['', 'curl/8.4.0', 'python-requests/2.31', 'Go-http-client/1.1', 'GPTBot/1.0', 'Mozilla/5.0 (compatible; AhrefsBot/7.0)',
        'Mozilla/5.0 HeadlessChrome/120']) assert.ok(isScraperAgent(ua), ua);
    for (const ua of [BROWSER['user-agent'], 'Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)',
        'Mozilla/5.0 (compatible; Googlebot/2.1)', 'facebookexternalhit/1.1', 'TelegramBot (like TwitterBot)']) assert.ok(!isScraperAgent(ua), ua);
});

test('scrapers are turned away from heavy routes but not from the home page', async () => {
    await withServer(async (base) => {
        const curl = { headers: { 'user-agent': 'curl/8.4.0' } };
        assert.strictEqual((await fetch(`${base}/`, curl)).status, 200);
        assert.strictEqual((await fetch(`${base}/`, { headers: { 'user-agent': 'UptimeRobot/2.0' } })).status, 200);
        assert.strictEqual((await fetch(`${base}/players/123`, curl)).status, 403);
        assert.strictEqual((await fetch(`${base}/api/leaderboard/players`, curl)).status, 403);
        assert.strictEqual((await fetch(`${base}/api/seasons`, curl)).status, 200);
        assert.notStrictEqual((await fetch(`${base}/players/123`, { headers: { 'user-agent': 'Discordbot/2.0' } })).status, 403);
    });
});

test('heavy API routes allow 15 requests per 10 s per client', async () => {
    await withServer(async (base) => {
        const statuses = [];
        for (let i = 0; i < 17; i++) statuses.push((await fetch(`${base}/api/analytics/meta`, { headers: BROWSER })).status);
        assert.ok(statuses.slice(0, 15).every((s) => s !== 429), statuses.join());
        assert.strictEqual(statuses[16], 429);
        // Map images on /api/match/ are not counted.
        assert.notStrictEqual((await fetch(`${base}/api/match/minimap/avg_x`, { headers: BROWSER })).status, 429);
    });
});

test('Cache-Control: no-store on /api, private on pages, long on static files', async () => {
    await withServer(async (base) => {
        assert.strictEqual((await fetch(`${base}/api/seasons`, { headers: BROWSER })).headers.get('cache-control'), 'no-store');
        assert.strictEqual((await fetch(`${base}/auth/me`, { headers: BROWSER })).headers.get('cache-control'), 'no-store');
        assert.match((await fetch(`${base}/terms`, { headers: BROWSER })).headers.get('cache-control'), /^private/);
        assert.match((await fetch(`${base}/`, { headers: BROWSER })).headers.get('cache-control'), /^private/);
        assert.match((await fetch(`${base}/images/transparent_toothlessssss.png`)).headers.get('cache-control'), /max-age=604800/);
    });
});

test('robots.txt keeps the home page and hides players, games and the API', async () => {
    await withServer(async (base) => {
        const text = await (await fetch(`${base}/robots.txt`)).text();
        for (const p of ['/players/', '/games/', '/api/']) assert.match(text, new RegExp(`^Disallow: ${p}$`, 'm'));
        assert.doesNotMatch(text, /^Disallow: \/$/m);
    });
});
