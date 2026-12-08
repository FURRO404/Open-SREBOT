#!/usr/bin/env node
// Self-check for the SQB export builder, the /data range checks and the
// client IP helper. Uses a throwaway database in a temp directory; it never
// touches STORAGE. Run with: npm test

const assert = require('assert');
const fs = require('fs');
const os = require('os');
const path = require('path');
const zlib = require('zlib');
const sqlite3 = require('sqlite3');

const sqbExport = require('../lib/sqb-export');
const { getClientIp } = require('../lib/security');

function run(db, sql, params = []) {
    return new Promise((resolve, reject) => db.run(sql, params, (err) => (err ? reject(err) : resolve())));
}

async function makeFixture(dir) {
    const db = new sqlite3.Database(path.join(dir, 'sq_battles.db'));
    await run(db, `CREATE TABLE match_summary (session_id TEXT PRIMARY KEY, map_name TEXT, endtime_unix INTEGER,
        winning_sq TEXT, losing_sq TEXT, winning_team_json TEXT, losing_team_json TEXT, game_type TEXT, mission_mode TEXT,
        received_unix INTEGER, winning_clan_id INTEGER, losing_clan_id INTEGER)`);
    await run(db, `CREATE TABLE player_games_hist (UID TEXT NOT NULL, nick TEXT NOT NULL, squadron_name TEXT NOT NULL,
        squadron_tagged TEXT NOT NULL, session_id TEXT NOT NULL, vehicle TEXT, vehicle_internal TEXT,
        ground_kills INTEGER NOT NULL DEFAULT 0, air_kills INTEGER NOT NULL DEFAULT 0, assists INTEGER NOT NULL DEFAULT 0,
        captures INTEGER NOT NULL DEFAULT 0, deaths INTEGER NOT NULL DEFAULT 0, victor_bool TEXT NOT NULL DEFAULT 'Loss',
        endtime_unix INTEGER NOT NULL DEFAULT 0, clan_id INTEGER, UNIQUE (UID, session_id, vehicle_internal))`);
    const games = [
        ['a1', Date.UTC(2026, 0, 10) / 1000],
        ['a2', Date.UTC(2026, 1, 10) / 1000],
        ['a3', Date.UTC(2026, 2, 10) / 1000],
    ];
    for (const [sid, ts] of games) {
        await run(db, `INSERT INTO match_summary VALUES (?, 'Map', ?, 'AAA', 'BBB', 'SECRET', 'SECRET', 'sqb', 'Domination', ?, 1, 2)`, [sid, ts, ts]);
        await run(db, `INSERT INTO player_games_hist VALUES ('100', 'pilot', 'AAA', '=AAA=', ?, 'Tank', 'tank_x', 2, 0, 1, 0, 1, 'Win', ?, 1)`, [sid, ts]);
        await run(db, `INSERT INTO player_games_hist VALUES ('0', 'coop/bot', 'AAA', '=AAA=', ?, 'Tank', 'tank_x', 0, 0, 0, 0, 0, 'Win', ?, 1)`, [sid, ts]);
    }
    await new Promise((resolve) => db.close(resolve));
}

function readLines(file) {
    return zlib.gunzipSync(fs.readFileSync(file)).toString('utf8').trim().split('\n').map((l) => JSON.parse(l));
}

async function checkBuilder() {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'sqb-export-check-'));
    try {
        await makeFixture(dir);
        const quiet = { info() {}, warn() {}, error() {} };
        const now = Date.UTC(2026, 2, 20) / 1000;
        const first = await sqbExport.buildExports({ storageRoot: dir, now, log: quiet });
        assert.deepStrictEqual(first.built.filter((b) => b.kind === 'month').map((b) => b.key), ['2026-01', '2026-02', '2026-03']);

        const manifest = sqbExport.loadManifest(dir);
        const jan = manifest.periods.month['2026-01'];
        assert.strictEqual(jan.closed, true);
        assert.strictEqual(manifest.periods.month['2026-03'].closed, false);
        const janFile = path.join(sqbExport.exportRoot(dir), jan.file);
        const crypto = require('crypto');
        assert.strictEqual(crypto.createHash('sha256').update(fs.readFileSync(janFile)).digest('hex'), jan.sha256);

        const lines = readLines(janFile);
        assert.deepStrictEqual(lines.map((l) => l.type), ['period', 'match', 'player']);
        assert.ok(!JSON.stringify(lines).includes('SECRET'), 'team JSON must not be exported');
        assert.ok(!JSON.stringify(lines).includes('coop/'), 'coop rows must not be exported');
        assert.strictEqual(lines[2].uid, '100');

        // Nothing changed: no rebuild.
        const second = await sqbExport.buildExports({ storageRoot: dir, now, log: quiet });
        assert.strictEqual(second.built.length, 0);

        // Month change: March is rebuilt once as final, April has no data.
        const april = Date.UTC(2026, 3, 2) / 1000;
        const third = await sqbExport.buildExports({ storageRoot: dir, now: april, log: quiet });
        const marchBuild = third.built.find((b) => b.kind === 'month' && b.key === '2026-03');
        assert.ok(marchBuild && marchBuild.reason === 'period-change');
        assert.strictEqual(sqbExport.loadManifest(dir).periods.month['2026-03'].closed, true);

        // Range = concatenation of the cached files.
        const m = sqbExport.loadManifest(dir);
        const range = sqbExport.resolveRange(m, 'month', '2026-01', '2026-03');
        assert.strictEqual(range.parts.length, 3);
        const joined = Buffer.concat(range.parts.map((p) => fs.readFileSync(sqbExport.partPath(dir, p))));
        const all = zlib.gunzipSync(joined).toString('utf8').trim().split('\n').map((l) => JSON.parse(l));
        assert.strictEqual(all.filter((l) => l.type === 'match').length, 3);

        assert.strictEqual(sqbExport.resolveRange(m, 'month', '2026-03', '2026-01').error, 'bad-order');
        assert.strictEqual(sqbExport.resolveRange(m, 'month', '../x', '2026-01').error, 'bad-range');
        assert.strictEqual(sqbExport.resolveRange(m, 'month', '2025-01', '2026-01').error, 'not-available');
        assert.strictEqual(sqbExport.resolveRange(m, 'year', '2026', '2026').error, 'bad-kind');
        assert.strictEqual(sqbExport.resolveRange(m, 'month', ['2026-01'], '2026-01').error, 'bad-range');
        assert.strictEqual(sqbExport.resolveRange(m, '__proto__', '2026-01', '2026-01').error, 'bad-kind');
        assert.strictEqual(sqbExport.partPath(dir, { file: '../../etc/passwd' }), null);
        assert.strictEqual(sqbExport.partPath(dir, { file: 'month/../../x.ndjson.gz' }), null);
    } finally {
        fs.rmSync(dir, { recursive: true, force: true });
    }
}

function checkClientIp() {
    const req = (remote, headers = {}) => ({ socket: { remoteAddress: remote }, headers });
    // Behind Traefik, edge peer is Cloudflare: trust CF-Connecting-IP.
    assert.strictEqual(getClientIp(req('172.18.0.5', { 'x-forwarded-for': '1.2.3.4, 162.158.1.1', 'cf-connecting-ip': '9.9.9.9' })), '9.9.9.9');
    // Behind Traefik, edge peer is not Cloudflare: forged header ignored.
    assert.strictEqual(getClientIp(req('172.18.0.5', { 'x-forwarded-for': '5.6.7.8', 'cf-connecting-ip': '9.9.9.9' })), '5.6.7.8');
    // Direct from a Cloudflare address.
    assert.strictEqual(getClientIp(req('::ffff:104.16.0.1', { 'cf-connecting-ip': '2001:db8::1' })), '2001:db8::1');
    // Direct from anyone else.
    assert.strictEqual(getClientIp(req('8.8.8.8', { 'cf-connecting-ip': '9.9.9.9', 'x-forwarded-for': '1.1.1.1' })), '8.8.8.8');
    // Garbage header from a Cloudflare peer falls back to the peer.
    assert.strictEqual(getClientIp(req('172.18.0.5', { 'x-forwarded-for': '162.158.1.1', 'cf-connecting-ip': 'nope' })), '162.158.1.1');
}

(async () => {
    checkClientIp();
    await checkBuilder();
    console.log('data export checks passed');
})().catch((err) => {
    console.error(err);
    process.exit(1);
});
