// Every API route against the synthetic storage volume of tests/fixtures.
// pytest builds the volume and runs this file (tests/world/test_node.py); run alone
// it needs SREBOT_TEST_STORAGE pointing at a built volume, else it skips.
const test = require('node:test');
const assert = require('node:assert');

const storage = process.env.SREBOT_TEST_STORAGE;
const skip = storage ? false : 'needs SREBOT_TEST_STORAGE (run through pytest)';
if (storage) {
    process.env.STORAGE_VOL_PATH = storage;
    process.env.SREBOT_API_BEARER_TOKEN = '';
}

const UID = '900009';
const SESSION = '112210f47de98115';
const VEHICLE = 'germ_flakpz_I_Gepard';

// [url, status, check(body)]. Season-specific URLs are added once the
// current season is known.
const CASES = [
    ['/health', 200, (b) => assert.ok(b.status)],
    ['/api/info', 200, (b) => assert.ok(Object.keys(b).length)],
    ['/api/i18n/vehicles', 200, (b) => assert.ok(Object.keys(b).length)],
    ['/api/i18n/vehicles?lang=de', 200],
    ['/api/i18n/vehicle-types', 200],
    ['/api/live', 200],
    [`/api/match/${SESSION}`, 200, (b) => assert.match(JSON.stringify(b), /ALPHA/)],
    [`/api/match/${SESSION}/replay`, 200],
    [`/api/match/${SESSION}/scoreboard`, 200],
    ['/api/match/ffffffff', 404],
    [`/api/games/search?players=${UID}`, 200, (b) => assert.ok(JSON.stringify(b).includes(SESSION))],
    [`/api/games/search?players=${UID},900010`, 200],
    ['/api/maps', 200],
    ['/api/seasons', 200],
    ['/api/search/Pilot', 200, (b) => assert.match(JSON.stringify(b), /Pilot/)],
    ['/api/players/search?q=Pilot0', 200],
    [`/api/players/search?uids=${UID},900010`, 200],
    [`/api/player/${UID}`, 200, (b) => assert.match(JSON.stringify(b), /Pilot09/)],
    ['/api/player/999999', 404],
    [`/api/player/${UID}/games`, 200],
    [`/api/player/${UID}/games?limit=5`, 200],
    [`/api/player/${UID}/history`, 200],
    [`/api/player/${UID}/dashboard`, 200],
    ['/api/leaderboard/players', 200],
    ['/api/leaderboard/players?group=squadron&squadron=ALPHA', 200],
    ['/api/leaderboard/players?q=Pilot&min_battles=1', 200],
    [`/api/leaderboard/players?vehicle_internal=${VEHICLE}`, 200],
    ['/api/leaderboard/vehicles', 200],
    ['/api/leaderboard/squadrons', 200, (b) => assert.match(JSON.stringify(b), /ALPHA/)],
    ['/api/leaderboard/stats', 200],
    ['/api/squadrons/resolve?short=ALPHA', 200, (b) => assert.match(JSON.stringify(b), /Alpha Wolves/)],
    ['/api/squadrons/resolve?shorts=ALPHA,BRAVO&tags=-DELTA-&longs=Charlie%20Wing', 200],
    ['/api/squadrons/resolve?names=Alpha%20Wolves', 200],
    ['/api/squadrons/ALPHA', 200, (b) => assert.match(JSON.stringify(b), /Alpha Wolves/)],
    ['/api/squadrons/Alpha%20Wolves', 200],
    ['/api/squadrons/NOSUCH', 200],
    ['/api/squadrons/ALPHA/history', 200],
    ['/api/squadrons/ALPHA/games', 200],
    ['/api/squadrons/ALPHA/games?limit=3', 200],
    ['/api/squadrons/ALPHA/comps', 200],
    ['/api/squadrons/ALPHA/comps?window_seconds=86400&min_size=2', 200],
    ['/api/analytics/maps/ALPHA', 200],
    ['/api/analytics/time/ALPHA', 200],
    ['/api/analytics/matchup/ALPHA', 200],
    ['/api/analytics/consistency/ALPHA', 200],
    ['/api/analytics/consistency/ALPHA?min_games=1', 200],
    ['/api/analytics/comps/ALPHA', 200],
    ['/api/analytics/meta', 400],
    ['/api/analytics/meta?br=7.3', 400],
    [`/api/analytics/player/maps/${UID}`, 200],
    [`/api/analytics/player/time/${UID}`, 200],
    [`/api/analytics/player/timeline/${UID}`, 200],
    [`/api/analytics/player/matchup/${UID}`, 200],
    [`/api/analytics/player/squadmates/${UID}`, 200],
    ['/api/analytics/vehicle-list', 200],
    [`/api/analytics/vehicle/stats/${VEHICLE}`, 200],
    [`/api/analytics/vehicle/players/${VEHICLE}`, 200],
    [`/api/analytics/vehicle/squadrons/${VEHICLE}`, 200],
    [`/api/analytics/vehicle/maps/${VEHICLE}`, 200],
    ['/api/nosuchroute', 404],
];

function seasonCases(season) {
    return [
        [`/api/player/${UID}?season=${season}`, 200],
        [`/api/player/${UID}/dashboard?season=${season}`, 200],
        [`/api/leaderboard/players?season=${season}`, 200],
        [`/api/leaderboard/vehicles?season=${season}&min_battles=1`, 200],
        [`/api/leaderboard/squadrons?season=${season}`, 200],
        [`/api/analytics/maps/ALPHA?season=${season}`, 200],
        [`/api/analytics/meta?season=${season}`, 200],
    ];
}

// Each route the app serves, as a regular expression over the request path.
function routePatterns(app) {
    const out = [];
    for (const layer of app._router.stack) {
        const mounted = layer.name === 'router' && layer.regexp.test('/api/x') && !layer.regexp.test('/x');
        const prefix = mounted ? '/api' : '';
        const routes = layer.route ? [layer.route] : (layer.handle.stack || []).map((l) => l.route).filter(Boolean);
        for (const route of routes) {
            const path = prefix + route.path;
            out.push({ path, re: new RegExp('^' + path.replace(/:[^/]+/g, '[^/]+') + '$') });
        }
    }
    return out;
}

test('every API route answers as expected', { skip }, async () => {
    const { app } = require('../app');
    const stats = require('../lib/stats');
    if (stats.refreshRollupState) await stats.refreshRollupState();
    const server = app.listen(0);
    const base = `http://127.0.0.1:${server.address().port}`;
    try {
        // The season the volume's games fall in: the latest that has started.
        const seasons = await (await fetch(`${base}/api/seasons`)).json();
        const now = Date.now() / 1000;
        const season = Object.keys(seasons).filter((id) => seasons[id].start <= now)
            .sort((a, b) => seasons[b].start - seasons[a].start)[0];
        assert.ok(season, 'the API lists a started season');
        const cases = [...CASES, ...seasonCases(season)];

        for (const [url, status, check] of cases) {
            const res = await fetch(base + url);
            const text = await res.text();
            assert.strictEqual(res.status, status, `${url}: ${text.slice(0, 200)}`);
            const body = JSON.parse(text);
            if (check) check(body);
        }

        const hit = cases.map(([url]) => url.split('?')[0]);
        const missing = routePatterns(app).filter((r) => !hit.some((u) => r.re.test(u)));
        assert.deepStrictEqual(missing.map((r) => r.path), [], 'routes without a test case');
    } finally {
        server.close();
    }
});
