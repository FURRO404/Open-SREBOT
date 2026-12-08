# SQB data exports (`/data`)

The `/data` page lets a visitor download squadron battle data for a range of
months or seasons. Nothing is built on request. A builder job writes one
compressed file per period ahead of time, and a download streams the cached
files for the requested range.

## What is exported

Source: `sq_battles.db` in `STORAGE_VOL_PATH`, opened **read-only**
(`SQ_BATTLES_DB_PATH` overrides the path).

Each file is gzip NDJSON, one JSON object per line, with a `type` field:

| `type`   | Source              | Fields |
|----------|---------------------|--------|
| `period` | -                   | `schema`, `kind` (`month`/`season`), `period`, `start`, `end` (UTC unix), `built_at` |
| `match`  | `match_summary`     | `session_id`, `map_name`, `mission_mode`, `game_type`, `endtime_unix`, `winning_sq`, `losing_sq`, `winning_clan_id`, `losing_clan_id` |
| `player` | `player_games_hist` | `session_id`, `uid`, `nick`, `squadron`, `squadron_tagged`, `clan_id`, `vehicle`, `vehicle_internal`, `ground_kills`, `air_kills`, `assists`, `captures`, `deaths`, `result`, `endtime_unix` |

Only fields the site already shows are exported. Player ids and nicks appear
on every public player page. The team JSON blobs, `received_unix`, tokens,
sessions and every other database are not read. Coop/AI rows
(`nick LIKE 'coop/%'`) are left out, as the stats API does.

A period holds the rows whose `endtime_unix` falls inside it. Months are UTC
calendar months. Seasons come from `data/seasons` (the same file the site
and `api/shared/seasons.js` use), from the first week's timestamp to the end of the
"until eos" day. Games between two seasons are in the month files only.

## Layout

```
$STORAGE_VOL_PATH/EXPORT/SQB/
  manifest.json                 sizes, SHA-256, row counts, build state
  month/2026-11.ndjson.gz
  season/2026-IV.ndjson.gz
  .build.lock                   present only while a build runs
```

`manifest.json` lists every period with `file`, `start`, `end`, `closed`,
`built_at`, `bytes`, `sha256`, `matches`, `players` and a row fingerprint.
`/api/data/manifest` serves the same list (without paths) so users can check
their download.

A range download is the period files joined in order. Joined gzip members are
one valid gzip stream, so `zcat sqb-month-2026-01_2026-03.ndjson.gz` gives one
NDJSON file, and each period starts with its `period` line. To check a range
against the manifest, split it at those lines, or download one period at a
time and compare `sha256sum` with the manifest.

## When the builder rebuilds

Each run reads a cheap fingerprint (row count and last `endtime_unix`) per
period, then for each period:

| Case | Action |
|------|--------|
| Not built yet, or the file is missing | build |
| Open period (now is inside it) and the copy is 23 h or older | rebuild (daily refresh) |
| Closed period last built while it was still open | rebuild once as final (**month/season change**) |
| Closed period whose fingerprint changed | rebuild (late data) |
| Anything else | skip |

The manifest records the current month and season; the log prints
`month changed` / `season changed` when they move. Files are written to a temp
file and renamed, so a download that is running keeps reading the old copy. A
lock file stops two builds from running at once (a lock older than 6 h is
taken over). The builder never deletes data; it only replaces its own export
files.

The first run builds every period since the first match, so it takes longer
than later runs. `--force` rebuilds everything.

## Running the builder

```bash
node scripts/build-sqb-exports.js          # or: npm run build:exports
node scripts/build-sqb-exports.js --force
```

It needs `STORAGE_VOL_PATH` (the same value as the web app). Run it hourly: a
run with nothing to do only reads row counts, and an hourly run catches a
month or season change within the hour while open periods still rebuild only
once a day. A once-a-day run also works; it then picks up a period change on
its next run.

Pick **one** of these:

### Coolify scheduled task (recommended)

In Coolify, open the SREBOT-web application, then **Scheduled Tasks > Add**:

- Name: `sqb-exports`
- Command: `node scripts/build-sqb-exports.js`
- Frequency: `7 * * * *` (hourly at :07; daily would be `10 0 * * *`)
- Container: the SREBOT-web container (default)

The task runs inside the app container, which already has `STORAGE_VOL_PATH`
and the storage volume mounted.

### Host cron (deploy user)

The deploy user is in the docker group, so a user crontab can run the builder
in the running container. Coolify container names change on redeploy, so find
the container by the Coolify label:

```cron
7 * * * * c=$(docker ps -q --filter label=coolify.applicationId=<APP_ID> | head -1) && [ -n "$c" ] && docker exec "$c" node scripts/build-sqb-exports.js >> "$HOME/logs/sqb-exports.log" 2>&1
```

### systemd user timer

```ini
# ~/.config/systemd/user/sqb-exports.service
[Service]
Type=oneshot
ExecStart=/bin/sh -c 'c=$(docker ps -q --filter label=coolify.applicationId=<APP_ID> | head -1); [ -n "$c" ] && docker exec "$c" node scripts/build-sqb-exports.js'

# ~/.config/systemd/user/sqb-exports.timer
[Timer]
OnCalendar=*-*-* *:07:00
Persistent=true

[Install]
WantedBy=timers.target
```

`systemctl --user enable --now sqb-exports.timer`. A user timer only runs
while the user has a session unless lingering is on (`loginctl enable-linger`,
which needs the server owner).

### In-process (no scheduler)

Set `SQB_EXPORT_INTERVAL_MINUTES=60` on the web app. The primary worker then
runs the builder 1 minute after start and every 60 minutes. It shares the web
process, so prefer one of the options above for a large database.

## Download limits

`/api/data/download?kind=month|season&from=<key>&to=<key>`:

- `kind`, `from` and `to` must match `YYYY-MM` or `YYYY-<roman>`, exist in the
  manifest, and be in order; at most 60 periods per download.
- File paths come from the manifest and are checked to stay inside
  `EXPORT/SQB`; the request never names a path.
- 6 downloads per IP per 10 minutes and 2 at a time, on top of the global
  limit. The IP is the real client IP (`getClientIp` in `lib/security.js`).
- Like every `/api/*` route it needs the Turnstile site session when Turnstile
  is configured, so the link works from the page and not from a bare script.

Page use is counted in `usage.db` (kind `page`, route `GET /data`), with no
visitor data.

## Check

`npm test` runs `scripts/check-data-export.js`: it builds exports from a
throwaway database in a temp directory and checks the files, checksums, period
change rebuild, range validation, path checks and the client IP rules.
