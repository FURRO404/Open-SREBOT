// Starts the website: `node web/server.js` (port SREBOT_WEB_PORT, 3001).
const { config, log } = require('./lib/config');
const { app, usage, requestLog } = require('./app');
const sqbExport = require('./lib/sqb-export');

// One counter at a time: two connections creating usage.db at once can
// deadlock (SQLITE_BUSY).
async function flushUsage() {
    for (const counter of Object.values(usage)) await counter.flush();
}
setInterval(flushUsage, 60 * 1000).unref();
requestLog.start();

async function shutdown() {
    await flushUsage();
    await requestLog.stop();
    process.exit(0);
}
process.once('SIGTERM', shutdown);
process.once('SIGINT', shutdown);

app.listen(config.PORT, () => {
    log.info(`[SERVER] Server running on port ${config.PORT}`);

    // Optional in-process export builder. Off by default: the documented way
    // is a scheduled job (docs/data-exports.md). The builder's lock keeps
    // runs from overlapping.
    if (config.IS_PRIMARY_WORKER && config.SQB_EXPORT_INTERVAL_MINUTES > 0) {
        const runExportBuild = () => sqbExport.buildExports({
            storageRoot: config.STORAGE_ROOT,
            dbPath: config.SQ_BATTLES_DB_PATH,
            log,
        }).catch(err => log.error('[SQB-EXPORT] build failed', err));
        setTimeout(runExportBuild, 60 * 1000);
        setInterval(runExportBuild, Math.max(5, config.SQB_EXPORT_INTERVAL_MINUTES) * 60 * 1000);
    }
});
