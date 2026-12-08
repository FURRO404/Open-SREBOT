// Every page and /api route of the website, with the stats API (api/) running
// in this process over the synthetic storage volume of tests/fixtures.
// pytest builds the volume and runs this file (tests/world/test_node.py); run
// alone it needs SREBOT_TEST_STORAGE pointing at a built volume, else it skips.
const test = require('node:test');
const assert = require('node:assert');
const path = require('path');

const storage = process.env.SREBOT_TEST_STORAGE;
const skip = storage ? false : 'needs SREBOT_TEST_STORAGE (run through pytest)';
if (storage) {
    process.env.STORAGE_VOL_PATH = storage;
    process.env.SREBOT_API_BEARER_TOKEN = '';
    process.env.TURNSTILE_SECRET_KEY = '';
}

const UID = '900009';
const SESSION = '112210f47de98115';
const VEHICLE = 'germ_flakpz_I_Gepard';
const LEVEL = 'avg_stalingrad_factory';

// [method, url, status, check(res, body)]. `body` is text, JSON or a Buffer.
const html = (re) => (res, body) => {
    assert.match(res.headers.get('content-type'), /html/);
    if (re) assert.match(body, re);
};
const json = (check) => (res, body) => {
    assert.match(res.headers.get('content-type'), /json/);
    if (check) check(body);
};
const png = (res, body) => {
    assert.match(res.headers.get('content-type'), /image\/png/);
    assert.ok(body.length > 1000);
};

const CASES = [
    ['GET', '/', 200, html()],
    ['GET', '/?lang=de', 200, html()],
    ['GET', '/terms', 200, html()],
    ['GET', '/docs', 200, html()],
    ['GET', '/leaderboard/players', 200, html()],
    ['GET', '/leaderboard/vehicles', 200, html()],
    ['GET', '/leaderboard/stats', 200, html()],
    ['GET', '/leaderboard/comparison', 200, html()],
    ['GET', '/leaderboard/squadrons', 200, html()],
    ['GET', '/leaderboard', 302],
    ['GET', '/analytics', 200, html()],
    ['GET', '/squadrons', 200, html()],
    ['GET', '/games', 200, html()],
    ['GET', '/support', 302],
    ['GET', '/timeline', 200, html()],
    ['GET', '/dashboard', 200, html()],
    ['GET', `/games/${SESSION}`, 200, html()],
    ['GET', '/games/not-hex', 400, html()],
    ['GET', '/squadrons/ALPHA', 301],
    ['GET', '/squadrons/Alpha%20Wolves', 301],
    ['GET', '/squadrons/NOSUCH', 404, html()],
    ['GET', `/players/${UID}`, 200, html(/Pilot09/)],
    ['GET', '/players/999999', 404, html()],
    ['GET', '/data', 200, html()],
    ['GET', '/no-such-page', 404, html()],
    ['GET', '/constants/seasons', 200],
    ['GET', '/fonts/symbols_skyquake.ttf', 200],
    ['GET', '/auth/me', 200, json((b) => assert.deepStrictEqual(b, { signedIn: false }))],
    ['POST', '/auth/login/start', 400, json()],
    ['POST', '/auth/login/poll', 200, json((b) => assert.strictEqual(b.state, 'idle'))],
    ['POST', '/auth/login/cancel', 200, json((b) => assert.strictEqual(b.state, 'idle'))],
    ['POST', '/auth/logout', 200, json((b) => assert.strictEqual(b.ok, true))],
    ['POST', '/api/turnstile/verify', 200, json((b) => assert.strictEqual(b.skipped, true))],
    ['GET', '/api/turnstile/session', 200, json()],
    ['GET', `/api/player/${UID}`, 200, json((b) => assert.match(JSON.stringify(b), /Pilot09/))],
    ['GET', '/api/player/abc', 400, json()],
    ['GET', `/api/player/${UID}/games`, 200, json()],
    ['GET', `/api/player/${UID}/history`, 200, json()],
    ['GET', '/api/search/Pilot', 200, json()],
    ['GET', '/api/search/P', 400, json()],
    ['GET', '/api/players/search?q=Pilot', 200, json()],
    ['GET', `/api/dashboard?uid=${UID}`, 401, json()],
    ['GET', `/api/match/${SESSION}`, 200, json()],
    ['GET', `/api/match/${SESSION}/replay`, 200, json()],
    ['GET', `/api/match/${SESSION}/replay-canvas`, 200, json()],
    ['GET', `/api/games/search?players=${UID}`, 200, json()],
    ['GET', '/api/maps', 200, json()],
    ['GET', '/api/analytics/vehicle-list', 200, json()],
    ['GET', `/api/analytics/vehicle/stats/${VEHICLE}`, 200, json()],
    ['GET', `/api/analytics/player/maps/${UID}`, 200, json()],
    ['GET', '/api/analytics/maps/ALPHA', 200, json()],
    ['GET', '/api/i18n/vehicles', 200, json()],
    ['GET', '/api/squadrons/ALPHA', 200, json((b) => assert.match(JSON.stringify(b), /Alpha Wolves/))],
    ['GET', '/api/squadrons/ALPHA/history', 200, json()],
    ['GET', '/api/squadrons/ALPHA/games', 200, json()],
    ['GET', '/api/leaderboard/players', 200, json()],
    ['GET', '/api/leaderboard/vehicles', 200, json()],
    ['GET', '/api/leaderboard/stats', 200, json()],
    ['GET', '/api/leaderboard/squadrons', 200, json()],
    ['GET', '/api/stats', 200, json()],
    ['GET', '/api/seasons', 200, json()],
    ['GET', '/api/support', 200, json()],
    ['GET', '/api/vehicle-icons', 200, json()],
    ['GET', '/api/icons/type/tank', 404],
    ['GET', `/api/match/minimap/${LEVEL}`, 200],
    ['GET', `/api/match/background/${LEVEL}`, 200],
    ['GET', '/api/data/manifest', 404, json()],
    ['GET', '/api/data/download?kind=month&from=2026-01&to=2026-01', 404, json()],
];

// These need the game files (SREBOT_GAMEDATA_DIR): map art, the replay
// renderer, the recap fonts and the symbol font. Without them only their
// absence of a crash is checked.
const GAMEDATA = process.env.SREBOT_TEST_GAMEDATA === '1';
const needsGamedata = (url) => /\/api\/match\/(minimap|background)\/|replay-canvas|\/recap\/|^\/fonts\//.test(url);

function seasonCases(season) {
    return [
        ['GET', `/api/analytics/meta?season=${season}`, 200, json()],
        ['GET', `/squadron/5000001/recap/${season}.png`, 200, png],
        ['GET', `/players/${UID}/recap/${season}.png`, 200, png],
    ];
}

// Each GET/POST route the app serves, as a regular expression over the path.
function routePatterns(app) {
    const out = [];
    const add = (route) => {
        for (const method of Object.keys(route.methods)) {
            const re = '^' + route.path.replace(/\./g, '\\.').replace(/:[^/.]+/g, '[^/]+') + '$';
            out.push({ name: `${method.toUpperCase()} ${route.path}`, method: method.toUpperCase(), re: new RegExp(re) });
        }
    };
    for (const layer of app._router.stack) {
        if (layer.route) add(layer.route);
        else if (layer.name === 'router') layer.handle.stack.filter((l) => l.route).forEach((l) => add(l.route));
    }
    return out;
}

async function send(base, method, url) {
    const res = await fetch(base + url, {
        method,
        redirect: 'manual',
        headers: method === 'POST' ? { 'content-type': 'application/json', accept: 'application/json' }
            : { accept: url.startsWith('/api/') ? 'application/json' : 'text/html' },
        body: method === 'POST' ? '{}' : undefined,
    });
    const buf = Buffer.from(await res.arrayBuffer());
    const type = res.headers.get('content-type') || '';
    let body = buf;
    if (type.includes('json')) body = JSON.parse(buf.toString());
    else if (type.includes('text') || type.includes('javascript')) body = buf.toString();
    return { res, body };
}

test('every page and route of the website', { skip }, async () => {
    process.chdir(path.join(__dirname, '..'));
    const { app: api } = require('../../api/app');
    const stats = require('../../api/lib/stats');
    if (stats.refreshRollupState) await stats.refreshRollupState();
    const apiServer = api.listen(0);
    process.env.EXTERNAL_API_URL = `http://127.0.0.1:${apiServer.address().port}`;
    const { app } = require('../app');
    const server = app.listen(0);
    const base = `http://127.0.0.1:${server.address().port}`;
    try {
        const seasons = (await send(base, 'GET', '/api/seasons')).body;
        const now = Date.now() / 1000;
        const season = Object.keys(seasons).filter((id) => seasons[id].start <= now)
            .sort((a, b) => seasons[b].start - seasons[a].start)[0];
        const cases = [...CASES, ...seasonCases(season)];

        for (const [method, url, status, check] of cases) {
            const { res, body } = await send(base, method, url);
            if (!GAMEDATA && needsGamedata(url)) {
                assert.ok(res.status < 600, `${method} ${url}`);
                continue;
            }
            assert.strictEqual(res.status, status, `${method} ${url}: ${JSON.stringify(body).slice(0, 300)}`);
            if (check) check(res, body);
        }

        // Signed in: /auth/me names the player and /api/dashboard opens.
        const auth = require('../lib/auth');
        const { token } = await auth.createLocalSession({ uid: UID, nick: 'Pilot09', ip: '127.0.0.1' });
        let cookieName;
        auth.setSessionCookie({ cookie: (name) => { cookieName = name; } }, token);
        const signedIn = { headers: { cookie: `${cookieName}=${token}`, accept: 'application/json' } };
        const me = await (await fetch(`${base}/auth/me`, signedIn)).json();
        assert.strictEqual(me.signedIn, true);
        assert.strictEqual(String(me.uid), UID);
        const dashboard = await fetch(`${base}/api/dashboard`, signedIn);
        assert.strictEqual(dashboard.status, 200, await dashboard.clone().text());
        assert.match(JSON.stringify(await dashboard.json()), /Pilot09/);

        const hit = cases.map(([method, url]) => [method, url.split('?')[0]]);
        const missing = routePatterns(app)
            .filter((r) => !hit.some(([method, url]) => method === r.method && r.re.test(url)));
        assert.deepStrictEqual(missing.map((r) => r.name), [], 'routes without a test case');
    } finally {
        server.close();
        apiServer.close();
    }
});
