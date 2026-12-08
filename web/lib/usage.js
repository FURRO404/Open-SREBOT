// Anonymous use counts in STORAGE/usage.db, next to the bot's `command` and
// the API's `route` rows: `page` for HTML pages, `web` for the site's other
// routes (route pattern only, never the URL or the visitor), `download` for
// served data exports (kind and period). Search terms go to their own table
// (search_terms, see TermCounter); the player boxes search as you type.
const { UsageCounter, TermCounter } = require('../../api/shared/usage');
const { config, log } = require('./config');

const usage = {
    page: new UsageCounter(config.USAGE_DB_PATH, 'page', { log }),
    web: new UsageCounter(config.USAGE_DB_PATH, 'web', { log }),
    download: new UsageCounter(config.USAGE_DB_PATH, 'download', { log }),
    search: new TermCounter(config.USAGE_DB_PATH, { log, typed: ['player'] }),
};

// Counts the search terms once the request has succeeded. `terms` is a list
// of [kind, term]; empty terms are skipped.
function countSearch(req, res, terms) {
    res.on('finish', () => {
        if (res.statusCode < 200 || res.statusCode >= 400) return;
        for (const [kind, term] of terms) usage.search.hit(kind, term);
    });
}

module.exports = { usage, countSearch };
