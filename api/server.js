// SREBOT API entry point: `node api/server.js` (or `npm start` in api/).
// Reads the repo root .env, shared with the bot and the website.
require('dotenv').config({ path: require('path').join(__dirname, '..', '.env') });
// sqlite3 runs queries on the libuv pool; the default of 4 is shared with fs.
process.env.UV_THREADPOOL_SIZE = process.env.UV_THREADPOOL_SIZE || '8';

const { config, log } = require('./lib/core');
const { refreshRollupState } = require('./lib/stats');
const squadrons = require('./lib/squadrons');
const players = require('./lib/players');
const { app, warm, usage } = require('./app');

async function start() {
    await refreshRollupState();
    await Promise.all([squadrons.ensureLoaded(), players.ensureLoaded()]);
    setInterval(refreshRollupState, 30 * 1000).unref();
    app.listen(config.PORT, () => log.info(`SREBOT API on port ${config.PORT}`));
    setTimeout(warm, 2000).unref();
    usage.start();
}

// Write the last usage counts before the container stops.
for (const signal of ['SIGTERM', 'SIGINT']) {
    process.once(signal, () => {
        usage.stop().finally(() => process.exit(0));
    });
}

// A stray SQLite BUSY must not restart the container.
process.on('uncaughtException', (err) => log.error('Uncaught exception (continuing)', err));
process.on('unhandledRejection', (r) => log.error('Unhandled rejection (continuing)', r instanceof Error ? r : new Error(String(r))));

start().catch((err) => {
    log.error('Start failed', err);
    process.exit(1);
});
