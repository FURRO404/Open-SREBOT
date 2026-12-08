// HTML pages. Each route is counted as kind `page` in usage.db.
const fs = require('fs');
const express = require('express');
const { config, log } = require('../lib/config');
const { apiJson, getRosterMemberByUid } = require('../lib/upstream');

const router = express.Router();
const BOT_NAME = config.BOT_NAME;

function markPage(req, res, next) {
    req.usageKind = 'page';
    next();
}

function page(path, ...handlers) {
    router.get(path, markPage, ...handlers);
}

// A page that renders a view with no data of its own.
function view(path, name, locals = {}) {
    page(path, (req, res) => res.render(name, { botName: BOT_NAME, ...locals }));
}

function renderError(res, statusCode, error) {
    res.status(statusCode).render('404', { statusCode, error, botName: BOT_NAME });
}

function guildCount() {
    try {
        const report = fs.readFileSync(config.GUILDS_REPORT_PATH, 'utf8').trim();
        return report ? report.split('\n').length : 0;
    } catch {
        return 0; // the bot writes it on startup
    }
}

page('/', (req, res) => {
    res.render('index', {
        botName: BOT_NAME,
        metaTitle: "Toothless' SRE Bot",
        metaDescription: 'The Best Squadron Battles Bot.',
        metaUrl: `${config.SITE_URL.replace(/\/$/, '')}/`,
        metaThemeColor: '#90EE90',
    });
});

view('/terms', 'terms');
view('/docs', 'docs');
view('/leaderboard/players', 'leaderboard-players');
view('/leaderboard/vehicles', 'leaderboard-vehicles');
view('/leaderboard/stats', 'leaderboard-stats');
view('/leaderboard/comparison', 'leaderboard-comparison');
view('/leaderboard/squadrons', 'leaderboard-squadrons');
view('/analytics', 'analytics');
view('/squadrons', 'squadrons');
view('/games', 'games');

page('/leaderboard', (req, res) => res.redirect('/leaderboard/players'));
page('/support', (req, res) => res.redirect(config.SUPPORT_URL));

page('/timeline', (req, res) => {
    res.render('timeline', { botName: BOT_NAME, serverCount: guildCount() });
});

// A shell: signed out it shows a sign-in prompt, signed in it loads
// /api/dashboard after the first paint.
page('/dashboard', (req, res) => {
    res.set('Cache-Control', 'private, no-cache');
    res.render('dashboard', { botName: BOT_NAME, signedIn: !!req.authUser, activePage: 'dashboard' });
});

page('/games/:sessionId', (req, res) => {
    const { sessionId } = req.params;
    if (!/^[0-9a-fA-F]+$/.test(sessionId)) return renderError(res, 400, 'Invalid session ID format.');
    res.render('game-detail', { botName: BOT_NAME, sessionId, replayViewerUrl: config.REPLAY_VIEWER_URL });
});

function dateQuery(query) {
    const out = {};
    if (query.start_date) out.start_date = query.start_date;
    if (query.end_date) out.end_date = query.end_date;
    return out;
}

function upstreamErrorMessage(error, what, timeoutMessage) {
    if (error.name === 'AbortError' || error.name === 'TimeoutError') return [504, timeoutMessage];
    if (error.message && error.message.includes('ECONNREFUSED')) {
        return [503, 'Backend API is not running. Please ensure the API server on port 6000 is started.'];
    }
    return [503, `Unable to fetch ${what} data. Please try again later.`];
}

// Canonical squadron URLs are /squadrons/<clan_id>. A name (current or
// historical) is resolved through the API and redirected there.
page('/squadrons/:squadronname', async (req, res) => {
    const squadronName = req.params.squadronname;

    if (!/^\d+$/.test(squadronName)) {
        try {
            const { results } = await apiJson('/api/squadrons/resolve', { name: squadronName });
            const hit = Array.isArray(results) ? results.find(r => r && r.resolved && r.clan_id != null) : null;
            if (hit) {
                const qs = req.url.includes('?') ? req.url.slice(req.url.indexOf('?')) : '';
                return res.redirect(301, `/squadrons/${hit.clan_id}${qs}`);
            }
        } catch (err) {
            log.error('[Squadron Route] clan_id lookup failed', err);
        }
        return res.status(404).render('404', { error: `Squadron "${squadronName}" not found.`, botName: BOT_NAME });
    }

    try {
        const squadronData = await apiJson(`/api/squadrons/${encodeURIComponent(squadronName)}`,
            { ...dateQuery(req.query), vehicles: '0' });
        res.render('squadron-profile', { botName: BOT_NAME, squadronData });
    } catch (error) {
        log.error('Error fetching squadron data:', error);
        if (error.statusCode === 404) return renderError(res, 404, `Squadron "${squadronName}" not found.`);
        const [status, message] = upstreamErrorMessage(error, 'squadron',
            'Squadron data request timed out. This usually means the backend API is processing a large filtered query. Try without filters or try again in a moment.');
        renderError(res, status, message);
    }
});

const EMPTY_TOTALS = {
    totalBattles: 0,
    totalWins: 0,
    totalGroundKills: 0,
    totalAirKills: 0,
    totalKills: 0,
    totalAssists: 0,
    totalCaptures: 0,
    totalDeaths: 0,
    overallKDR: 0,
    overallWinRate: '0.0%',
};

function playerTotals(vehicles) {
    const totals = { ...EMPTY_TOTALS };
    if (!vehicles || vehicles.length === 0) return totals;
    for (const { stats } of vehicles) {
        totals.totalBattles += stats.total_battles || 0;
        totals.totalWins += stats.wins || 0;
        totals.totalGroundKills += stats.ground_kills || 0;
        totals.totalAirKills += stats.air_kills || 0;
        totals.totalAssists += stats.assists || 0;
        totals.totalCaptures += stats.captures || 0;
        totals.totalDeaths += stats.deaths || 0;
    }
    totals.totalKills = totals.totalGroundKills + totals.totalAirKills;
    totals.overallKDR = totals.totalDeaths > 0
        ? (totals.totalKills / totals.totalDeaths).toFixed(2)
        : (totals.totalKills > 0 ? totals.totalKills.toFixed(2) : '0.00');
    totals.overallWinRate = totals.totalBattles > 0
        ? ((totals.totalWins / totals.totalBattles) * 100).toFixed(1) + '%'
        : '0.0%';
    return totals;
}

page('/players/:uid', async (req, res) => {
    const uid = req.params.uid;
    if (!/^\d+$/.test(uid)) return renderError(res, 400, 'Invalid player UID format. UID must be numeric.');
    const own = req.authUser && String(req.authUser.uid) === uid ? { activePage: 'profile' } : {};

    try {
        let playerData;
        try {
            playerData = await apiJson(`/api/player/${uid}`, dateQuery(req.query));
        } catch (error) {
            if (error.statusCode !== 404) throw error;
            // Not in the stats yet: a roster member gets an empty profile.
            const member = await getRosterMemberByUid(uid);
            if (!member) {
                return res.status(404).render('404', { error: `Player with UID ${uid} not found.`, botName: BOT_NAME });
            }
            playerData = {
                uid,
                nick: member.nick || uid,
                squadron_name: member.tag_name || member.short_name || '',
                squadron_long_name: member.long_name || member.tag_name || member.short_name || '',
                squadron_clan_id: member.clan_id != null ? Number(member.clan_id) : null,
                performance: 0,
                vehicles: [],
                total_vehicles: 0,
                no_stats_yet: true,
            };
            return res.render('player', { botName: BOT_NAME, playerData, totals: { ...EMPTY_TOTALS }, ...own });
        }

        playerData.squadron_long_name = playerData.squadron_long_name || playerData.squadron_name;
        playerData.squadron_tag_name = playerData.squadron_name;
        res.render('player', { botName: BOT_NAME, playerData, totals: playerTotals(playerData.vehicles), ...own });
    } catch (error) {
        log.error('Error fetching player data:', error);
        const [status, message] = upstreamErrorMessage(error, 'player',
            'Player data request timed out. The backend API is taking too long to respond — try again in a moment.');
        renderError(res, status, message);
    }
});

module.exports = { router, markPage, guildCount };
