# gamedata/

War Thunder game files and art. They belong to Gaijin Entertainment. Much of
it comes from the War Thunder Datamine:
<https://github.com/gszabi99/War-Thunder-Datamine>. The bot and the website
read them from `$SREBOT_GAMEDATA_DIR`, or from this folder when it is unset.

| Path | Used by | Source |
| --- | --- | --- |
| `ICONS/*.png` | bot, web: scoreboard and replay icons (`not_found.png`, `disconnected.png`, `cap_icon.png`, `capture_a..d.png`, class icons such as `tank_icon.png`, `light.png`, `spaa.png`) | in git |
| `ICONS/FALLBACKS/*.png` | bot, web: class icons when a mini icon is missing | in git |
| `MAPS/FALLBACK.webp` | bot, web: background when a map has no art | in git |
| `MAPS/LEVELS/<level>.blkx` | bot: replay video map coordinates | in git |
| `MAPS/LEVELS/MISSIONS/` | bot: replay video mission files (else `WT_DATAMINE_DIR`) | in git |
| `char.vromfs.bin` | bot, web renderers: vehicle classes | script |
| `lang.vromfs.bin` | bot, web renderers: vehicle and weapon names | script |
| `FONTS/symbols_skyquake.ttf` | web: game symbol font | script |
| `ICONS/VEHICLES/<unit>.png` | bot, web: vehicle icons | script |
| `ICONS/MINIS/<unit>_ico.png` | bot, web: small vehicle silhouettes (replay video) | script |
| `level_catalog.json` | web: level and mission names, to find map art | `scripts/build_level_catalog.py` |
| `FONTS/arial_unicode_ms.otf` | bot: scoreboard and recap text | by hand |
| `MAPS/<level>.jpg` or `.png` | bot, web: scoreboard and match backgrounds, named after the level key (`avg_arctic.jpg`), never the display name | by hand |
| `MAPS/MINIMAPS/<level>.png` | bot, web: replay video and canvas minimaps | by hand |

"script" means `python scripts/update_game_files.py [DIR]`: the vromfs
files and the symbol font come from a local War Thunder install
(`--wt-dir` or `WAR_THUNDER_DIR`, else the Steam libraries), the icons from
the datamine (the mini icons need `rsvg-convert`).
`scripts/build_level_catalog.py` needs a datamine clone. "by hand" files are
not in git; copy them in yourself.

Scoreboards, vehicle names, recaps and replay images need these files.
