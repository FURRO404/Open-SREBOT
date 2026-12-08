#!/usr/bin/env node
// Summary of the request log (STORAGE/requests.db, see lib/request-log.js):
// totals, share with a valid cookie, top user-agent families, distinct hashed
// clients per day and top routes. Read only.
//
//   node web/scripts/request-stats.js [--days N] [--db PATH] [--top N]
//
// The database defaults to $STORAGE_VOL_PATH/requests.db.
const path = require('path');
const sqlite3 = require('sqlite3');

function arg(name, fallback) {
    const i = process.argv.indexOf(name);
    return i > 0 && process.argv[i + 1] ? process.argv[i + 1] : fallback;
}

const DAYS = Number(arg('--days', 14));
const TOP = Number(arg('--top', 15));
const DB = arg('--db', path.join(process.env.STORAGE_VOL_PATH || '.', 'requests.db'));

// [family, pattern], first match wins.
const FAMILIES = [
    ['(empty)', /^$/],
    ['Googlebot', /googlebot|google-inspectiontool|googleother/i],
    ['Bingbot', /bingbot|bingpreview/i],
    ['Discordbot', /discordbot/i],
    ['Other bot/crawler', /bot\b|bot\/|crawl|spider|slurp|scrapy|headless|lighthouse|preview|monitor|uptime/i],
    ['curl', /^curl\//i],
    ['wget', /^wget\//i],
    ['python', /python|aiohttp|httpx/i],
    ['Go', /go-http-client/i],
    ['node/axios', /node-fetch|axios|undici|^node/i],
    ['Java/okhttp', /java\/|okhttp|apache-httpclient/i],
    ['Edge', /edg\//i],
    ['Opera', /opr\//i],
    ['Firefox', /firefox\//i],
    ['Chrome', /chrome\/|crios\//i],
    ['Safari', /safari\//i],
];

function family(ua) {
    for (const [name, re] of FAMILIES) if (re.test(ua || '')) return name;
    return 'Other';
}

function all(db, sql, params = []) {
    return new Promise((resolve, reject) => db.all(sql, params, (err, rows) => (err ? reject(err) : resolve(rows))));
}

const pct = (n, d) => (d ? `${((100 * n) / d).toFixed(1)}%` : '-');

function table(rows, total) {
    for (const [name, n] of rows) console.log(`  ${String(n).padStart(8)}  ${pct(n, total).padStart(6)}  ${name}`);
}

async function main() {
    const db = await new Promise((resolve, reject) => {
        const d = new sqlite3.Database(DB, sqlite3.OPEN_READONLY, (err) => (err ? reject(err) : resolve(d)));
    });
    const since = Math.floor(Date.now() / 1000) - DAYS * 86400;
    const where = 'WHERE ts >= ?';

    const [t] = await all(db, `SELECT COUNT(*) n, SUM(site_ok) site, SUM(ts_ok) ts,
        SUM(site_ok OR ts_ok) anyc, SUM(via_cf) cf, SUM(status >= 400) err, MIN(ts) first, MAX(ts) last
        FROM requests ${where}`, [since]);
    const total = t.n || 0;
    console.log(`${DB}, last ${DAYS} days`);
    if (!total) {
        console.log('no rows');
        return;
    }
    const iso = (s) => new Date(s * 1000).toISOString().slice(0, 16).replace('T', ' ');
    console.log(`\nTotals: ${total} requests, ${iso(t.first)} .. ${iso(t.last)} UTC`);
    console.log(`  with valid cookie (site or Turnstile): ${t.anyc} (${pct(t.anyc, total)})`);
    console.log(`  site cookie ${pct(t.site, total)}, Turnstile cookie ${pct(t.ts, total)}`);
    console.log(`  via Cloudflare ${pct(t.cf, total)}, status >= 400 ${pct(t.err, total)}`);

    console.log('\nBy kind (requests, with cookie):');
    for (const r of await all(db, `SELECT kind, COUNT(*) n, SUM(site_ok OR ts_ok) c FROM requests ${where}
        GROUP BY kind ORDER BY n DESC`, [since])) {
        console.log(`  ${String(r.n).padStart(8)}  ${pct(r.c, r.n).padStart(6)} cookie  ${r.kind}`);
    }

    const fam = new Map();
    const famCookie = new Map();
    for (const r of await all(db, `SELECT ua, COUNT(*) n, SUM(site_ok OR ts_ok) c FROM requests ${where} GROUP BY ua`, [since])) {
        const f = family(r.ua);
        fam.set(f, (fam.get(f) || 0) + r.n);
        famCookie.set(f, (famCookie.get(f) || 0) + r.c);
    }
    console.log('\nTop user-agent families (requests, share, with cookie):');
    for (const [name, n] of [...fam].sort((a, b) => b[1] - a[1]).slice(0, TOP)) {
        console.log(`  ${String(n).padStart(8)}  ${pct(n, total).padStart(6)}  ${pct(famCookie.get(name), n).padStart(6)} cookie  ${name}`);
    }

    console.log('\nDistinct hashed clients per UTC day (hashes do not link across days):');
    for (const r of await all(db, `SELECT day, COUNT(DISTINCT client) c, COUNT(*) n,
        COUNT(DISTINCT CASE WHEN site_ok OR ts_ok THEN client END) cc
        FROM requests ${where} GROUP BY day ORDER BY day`, [since])) {
        console.log(`  ${r.day}  ${String(r.c).padStart(6)} clients  ${String(r.cc).padStart(6)} with cookie  ${String(r.n).padStart(8)} requests`);
    }

    console.log('\nTop routes:');
    table((await all(db, `SELECT route, COUNT(*) n FROM requests ${where} GROUP BY route ORDER BY n DESC LIMIT ?`,
        [since, TOP])).map((r) => [r.route, r.n]), total);
    db.close();
}

main().catch((err) => {
    console.error(err.message);
    process.exit(1);
});
