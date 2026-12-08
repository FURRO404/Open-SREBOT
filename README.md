# SREBOT

A Discord bot for War Thunder squadron battles (SQB). It follows every SQB
match through a replay stream, posts scoreboards to the servers that track a
squadron, and answers slash commands about squadrons, players, vehicles and
ratings. A read-only HTTP API and a website (both in this repo) serve the
same data.

> **The closed part.** Live game data (squadron points, the squadron
> leaderboard, player profiles) comes from a private game API module that is
> not in this repository. It is available upon request: ask in the support
> Discord, <https://discord.gg/BCvkK8JhPe>.
>
> Without it everything else works: the replay stream, scoreboards and
> autologs, match history, player and squadron stats from stored matches,
> the API, the website and the relay gateway. The scheduled game API tasks
> stay off, and commands that need live data say it is not available.

## Layout

```
bot/             the bot (python -m bot); bot/gamedata/: game file readers
api/             read-only HTTP API (Node)
web/             website (Node, EJS)
relay_gateway/   keyed proxy and websocket fan-out in front of the API
gamedata/        the game files (partly in git; see gamedata/README.md)
scripts/         maintenance: update_game_files.py, build_level_catalog.py
data/            season schedule, news, blacklist example
docker/          one Dockerfile per service
tests/           Python tests; api/test/ and web/test/: Node tests
```

## Setup

Needs Python 3.12+, Node 18+, ffmpeg and the game files.

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
(cd api && npm ci) && (cd web && npm ci && npm run build:css)
cp env.example .env                         # then fill it in
.venv/bin/python scripts/update_game_files.py   # see gamedata/README.md
```

To load the private module, set `SREBOT_PRIVATE_DIR` to the directory that
holds its `srebot_gameapi` package (`bot/services/game_backend.py`).

## Run

```bash
.venv/bin/python -m bot                     # the bot
node api/server.js                          # API, port 6000
node web/server.js                          # website, port 3001
.venv/bin/python -m relay_gateway.gateway   # relay gateway, port 18081
```

Docker: `docker build -f docker/<bot|api|web|relay>.Dockerfile .` from the
repo root. Mount the storage volume at `STORAGE_VOL_PATH` and, for the bot
and web, the game files at `SREBOT_GAMEDATA_DIR`.

## Storage

All state lives under `STORAGE_VOL_PATH`: SQLite databases, replay files,
guild settings, account links and `BLACKLIST.json` (shape in
`data/BLACKLIST.example.json`). Every setting is in `env.example`.

## Tests

```bash
.venv/bin/python -m pytest
.venv/bin/ruff check .
```

One run covers the commands, autolog, scheduled posts, relay gateway and the
Node suites, on a synthetic storage volume with a fake game API. Tests that
need the game art skip unless `SREBOT_GAMEDATA_DIR` is set.

## License

AGPL-3.0; see `LICENSE`. War Thunder and its game files, names and art are
the property of Gaijin Entertainment. This project is not affiliated with
Gaijin.
