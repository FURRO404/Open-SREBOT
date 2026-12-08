#!/usr/bin/env node
// Builds the cached SQB exports in $STORAGE_VOL_PATH/EXPORT/SQB.
// Safe to run often: a run that finds nothing new only reads row counts.
//
//   node scripts/build-sqb-exports.js            normal run
//   node scripts/build-sqb-exports.js --force    rebuild every period
//
// Env: STORAGE_VOL_PATH (required), SQ_BATTLES_DB_PATH (default
// $STORAGE_VOL_PATH/sq_battles.db, opened read-only).

const path = require('path');
try {
    require('dotenv').config({ path: path.join(__dirname, '..', '..', '.env') });
} catch { /* production passes env directly */ }

const { buildExports } = require('../lib/sqb-export');

async function main() {
    const storageRoot = (process.env.STORAGE_VOL_PATH || '').trim();
    if (!storageRoot) {
        console.error('STORAGE_VOL_PATH must be set');
        process.exit(2);
    }
    const result = await buildExports({
        storageRoot,
        dbPath: process.env.SQ_BATTLES_DB_PATH || undefined,
        force: process.argv.includes('--force'),
    });
    console.log(JSON.stringify(result));
}

main().catch((err) => {
    console.error('[SQB-EXPORT] build failed:', err);
    process.exit(1);
});
