"""The scoreboard image posted for a finished squadron battle.

The board is drawn at the size of the map art (2560x1440) on a blurred,
vignetted map background, then scaled down and saved as PNG. Team 1 sits on
the left; team 2 is the mirror image on the right. Each team shows its
squadron name (green for the winner, red for the loser, yellow for a draw),
its squadron point change, its comp (``2F / 5T / 1AA``), one row per player
and its session W/L record.
"""
import asyncio
import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from bot.config import FONTS_DIR, ICONS_DIR, MAPS_DIR
from bot.gamedata.data_parser import apply_vehicle_name_filters, count_unit_types

#: Shown when a level has no art of its own: most air and naval maps. Uppercase
#: so it can never collide with a level key.
FALLBACK_BACKGROUND = MAPS_DIR / "FALLBACK.webp"
TEXT_FONT_PATH = FONTS_DIR / "arial_unicode_ms.otf"

#: The flat background, when there is no map art at all, has the art's size, so
#: every size derived from the width (fonts, columns) is the same either way.
FLAT_SIZE = (2560, 1440)
FLAT_COLOR = (25, 28, 32, 255)
BLUR_RADIUS = 2
#: The saved image is this fraction of the drawn one, in each direction.
OUTPUT_SCALE = 0.42

WHITE = (255, 255, 255, 255)
GREEN = (60, 255, 60, 255)
RED = (255, 60, 60, 255)
GREY = (200, 200, 200, 255)
DIM = (150, 150, 150, 255)
YELLOW = (255, 255, 0, 255)
NICK = (250, 227, 200, 255)

#: Unit-type codes in the order a comp is written.
COMP_ORDER = ("F", "B", "H", "L", "T", "AA", "?")


@dataclass(frozen=True)
class StatColumn:
    key: str      # player field
    icon: str     # file under ICONS_DIR
    color: tuple  # color of a value above zero


#: The five stat columns, left to right for team 1 (team 2 shows them mirrored).
STAT_COLUMNS = (
    StatColumn("air_kills", "fighter_icon.png", GREEN),
    StatColumn("ground_kills", "tank_icon.png", GREEN),
    StatColumn("assists", "assists_icon.png", (230, 150, 90, 255)),
    StatColumn("deaths", "deaths_icon.png", (255, 20, 20, 255)),
    StatColumn("captures", "cap_icon.png", YELLOW),
)

# Font sizes as a fraction of the board width.
FONT_SCALES = {
    "title": 0.04, "team": 0.03, "body": 0.0175, "stat": 0.022,
    "comp": 0.018, "winloss": 0.023, "info": 0.016, "small": 0.014,
}


# ---------------------------------------------------------------------------
# Squadron names
# ---------------------------------------------------------------------------

def _normalize_squad_key(value: str | None) -> str:
    """Casefold and collapse whitespace, so replay and preference names compare."""
    if not value:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip().casefold()


def _unwrap_tagged_squadron(value: str | None) -> str:
    """Drop the one-character wrapper of a squadron tag (``-ABC-`` -> ``ABC``)."""
    if not value:
        return ""
    value = str(value).strip()
    return value[1:-1] if len(value) > 2 else value


def _team_squad_identities(team_data: dict) -> set[str]:
    """Every normalized name a replay team can be matched by."""
    tagged = team_data.get("squadron_tagged")
    candidates = (team_data.get("squadron"), team_data.get("squadron_short"), tagged,
                  _unwrap_tagged_squadron(tagged))
    return {key for key in map(_normalize_squad_key, candidates) if key}


def _format_duration(seconds) -> str | None:
    """The header's match length, or None when it is unknown or zero."""
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return None
    if total <= 0:
        return None
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"Duration: {hours:02d}:{minutes:02d}:{secs:02d}"


def _format_hms(seconds: int) -> str:
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def _signed(value: int) -> str:
    return f"+{value}" if value > 0 else str(value)


def _points_fill(value: int) -> tuple:
    return GREEN if value > 0 else RED if value < 0 else GREY


# ---------------------------------------------------------------------------
# Colors
# ---------------------------------------------------------------------------

def get_pts_color(value: int | None) -> tuple[int, int, int, int]:
    """Color of a player's points: green at 1500 and below, through yellow
    (1600), orange (1750) and red-orange (1850) to red at 1900 and above."""
    if value is None:
        return (180, 180, 180, 255)
    value = min(max(value, 1500), 1900)
    if value < 1600:
        return (int(255 * (value - 1500) / 100.0), 255, 0, 255)
    if value < 1750:
        return (255, int(255 - 115 * (value - 1600) / 150.0), 0, 255)
    if value < 1850:
        return (255, int(140 - 80 * (value - 1750) / 100.0), 0, 255)
    return (255, int(60 - 60 * (value - 1850) / 50.0), 0, 255)


def get_gradient_color(win_rate: float) -> tuple[int, int, int, int]:
    """Red at 0%, yellow at 50%, green at 100%."""
    win_rate = max(0, min(100, win_rate))
    if win_rate <= 50:
        return (255, int(255 * (win_rate / 50)), 0, 255)
    return (int(255 * (1 - (win_rate - 50) / 50)), 255, 0, 255)


# ---------------------------------------------------------------------------
# Cached art
# ---------------------------------------------------------------------------

@lru_cache(maxsize=4)
def load_fonts(base_width: int) -> dict[str, ImageFont.FreeTypeFont]:
    """The board's fonts, sized from its width."""
    return {name: ImageFont.truetype(TEXT_FONT_PATH, int(base_width * scale))
            for name, scale in FONT_SCALES.items()}


@lru_cache(maxsize=200)
def _load_icon_cached(icon_path_str: str, size_tuple: tuple | None, resample_mode: int) -> Image.Image:
    img = Image.open(Path(icon_path_str)).convert("RGBA")
    if size_tuple:
        img = img.resize(size_tuple, resample_mode)
    return img


def load_cached_icon(icon_path, size=None, resample_filter=Image.Resampling.LANCZOS) -> Image.Image:
    """An RGBA icon, resized to `size` when given. Kept in an LRU cache."""
    return _load_icon_cached(str(icon_path), tuple(size) if size else None, int(resample_filter))


@lru_cache(maxsize=20)
def _load_map_background_cached(map_path_str: str, blur_radius: int) -> Image.Image:
    return Image.open(Path(map_path_str)).convert("RGBA").filter(ImageFilter.GaussianBlur(radius=blur_radius))


def load_cached_map_background(map_path, blur_radius: int = BLUR_RADIUS) -> Image.Image:
    """A blurred RGBA map background. Kept in an LRU cache."""
    return _load_map_background_cached(str(map_path), blur_radius)


def make_vignette(width, height, base_alpha=140, max_alpha=175, power=4) -> Image.Image:
    """An "L" mask that is `base_alpha` at the center and `max_alpha` at the edges."""
    base_alpha = max(0, min(255, base_alpha))
    max_alpha = max(base_alpha, max(0, min(255, max_alpha)))
    y, x = np.ogrid[:height, :width]
    cx, cy = width / 2.0, height / 2.0
    d = np.clip(np.sqrt(((x - cx) / cx) ** 2 + ((y - cy) / cy) ** 2), 0, 1)
    alpha = np.clip(base_alpha + (max_alpha - base_alpha) * (d ** power), 0, 255).astype(np.uint8)
    return Image.fromarray(alpha, mode="L")


def _background_path(level_path: str) -> str | None:
    """The art for a level ("levels/avg_sweden.bin" -> MAPS/avg_sweden.jpg|png).

    Matching on the level, not on the display name, matters: air and ground
    Vietnam are both "Vietnam". Levels without art get FALLBACK_BACKGROUND.
    """
    stem = Path(level_path).stem
    if stem:
        for candidate in (MAPS_DIR / f"{stem}.jpg", MAPS_DIR / f"{stem}.png"):
            if candidate.is_file():
                return str(candidate)
    if FALLBACK_BACKGROUND.is_file():
        logging.info(f"[Scoreboard] No art for level {level_path!r}; using fallback")
        return str(FALLBACK_BACKGROUND)
    return None


def _load_background(level_path: str) -> Image.Image:
    path = _background_path(level_path)
    if path is None:
        logging.warning(f"[Scoreboard] No map image for level {level_path!r}; flat background")
        return Image.new("RGBA", FLAT_SIZE, FLAT_COLOR)
    try:
        return load_cached_map_background(path, blur_radius=BLUR_RADIUS)
    except Exception as e:
        logging.error(f"[Scoreboard] Failed to open map image {path}: {e}")
        raise


def _dark_overlay(width: int, height: int) -> Image.Image:
    """A black layer, vignetted, that the board is drawn on."""
    clear = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    black = Image.new("RGBA", (width, height), (0, 0, 0, 255))
    return Image.composite(black, clear, make_vignette(width, height, base_alpha=140, max_alpha=175, power=4))


# ---------------------------------------------------------------------------
# Drawing
# ---------------------------------------------------------------------------

def _width(draw, text, font) -> int:
    box = draw.textbbox((0, 0), text, font=font)
    return box[2] - box[0]


def _height(draw, text, font) -> int:
    box = draw.textbbox((0, 0), text, font=font)
    return box[3] - box[1]


def _match_squad_diffs(diffs, team_data: dict) -> dict | None:
    """The point diffs for this team: matched on its long name, then its short name."""
    if not isinstance(diffs, dict):
        return None
    by_key = {}
    for key, value in diffs.items():
        norm = _normalize_squad_key(key)
        if norm and norm not in by_key:
            by_key[norm] = value
    short = team_data.get("squadron_short") or team_data.get("squadron", "Unknown")
    for candidate in (team_data.get("squadron_long", "Unknown"), short):
        key = _normalize_squad_key(candidate)
        if key in by_key:
            return by_key[key]
    return None


def _winloss(wl: dict, squadron: str):
    """(wins, losses, "70%", color) for the session record, or None when it has no games."""
    stats = wl.get(squadron, {"wins": 0, "losses": 0})
    wins, losses = stats["wins"], stats["losses"]
    if wins + losses <= 0:
        return None
    rate = wins / (wins + losses) * 100
    return str(wins), str(losses), f"{rate:.0f}%", get_gradient_color(rate)


class Board:
    """One scoreboard being drawn: the canvas, its fonts and the match-wide data."""

    def __init__(self, background: Image.Image, *, winning_team, diffs, is_draw):
        self.background = background
        self.width, self.height = background.size
        self.overlay = _dark_overlay(self.width, self.height)
        self.draw = ImageDraw.Draw(self.overlay)
        self.fonts = load_fonts(self.width)
        self.body_size = int(self.width * FONT_SCALES["body"])
        self.stat_size = int(self.width * FONT_SCALES["stat"])
        self.winning_team = winning_team
        self.diffs = diffs
        self.is_draw = is_draw

    def text(self, xy, text, font, fill, **kwargs):
        self.draw.text(xy, text, font=self.fonts[font], fill=fill, **kwargs)

    def paste(self, img, xy):
        self.overlay.paste(img, xy, img)

    # -- header ------------------------------------------------------------
    def draw_match_info(self, match_details: dict) -> None:
        """Session id and server top-left; time, duration and delay top-right."""
        pad = 25  # 15 padding + 10 inset
        ts_epoch = int(match_details["utc_timestamp"])
        lines_right = [(datetime.fromtimestamp(ts_epoch, tz=timezone.utc).strftime("%H:%M:%S - %Y-%m-%d UTC"), GREY)]
        duration = _format_duration(match_details.get("duration"))
        if duration:
            lines_right.append((duration, GREY))
        delay = self._delivery_delay(match_details.get("received_unix"), ts_epoch)
        if delay is not None:
            lines_right.append((f"TTL: {_format_hms(delay)}", RED if delay > 300 else GREY))

        session = f"{match_details['session_id']}"
        self.text((pad, pad), session, "info", DIM)
        cluster = str(match_details.get("cluster") or "").strip()
        if cluster:
            self.text((pad, pad + _height(self.draw, session, self.fonts["info"]) + 20),
                      f"Server: {cluster}", "info", DIM)

        y = pad
        for text, fill in lines_right:
            self.text((self.width - _width(self.draw, text, self.fonts["info"]) - pad, y), text, "info", fill)
            y += _height(self.draw, text, self.fonts["info"]) + 20

    @staticmethod
    def _delivery_delay(received_raw, ts_epoch: int) -> int | None:
        """Seconds between the match end and its arrival, when a minute or more."""
        if received_raw is None:
            return None
        try:
            delay = int(received_raw) - ts_epoch
        except (TypeError, ValueError):
            return None
        return delay if delay >= 60 else None

    def draw_title(self, map_file: str) -> int:
        """Center the map name (without a "[mode]" prefix). Returns where the teams start."""
        title = re.sub(r"^\s*\[[^]]+\]\s*", "", map_file)
        y = 50
        self.text(((self.width - _width(self.draw, title, self.fonts["title"])) // 2, y - 15), title, "title", WHITE)
        y += _height(self.draw, title, self.fonts["title"]) + 40
        # The winner line is not drawn (team colors say who won); its height still sets the layout.
        winner_line = "DRAW" if self.is_draw else f"Winner - {self.winning_team}"
        return y + _height(self.draw, winner_line, self.fonts["title"]) + 60

    def draw_separator(self, x: int, top: int, bar_color: str) -> None:
        fill = {"win": GREEN, "loss": RED, "draw": YELLOW}.get(bar_color, WHITE)
        self.draw.line([(x, top - 50), (x, self.height - 50)], fill=fill, width=5)

    def draw_winloss(self, x: int, y: int, record) -> None:
        """``7W - 3L - 70%``: wins green, losses red, the rate on the red-green scale."""
        wins, losses, percent, pct_fill = record
        for part, fill in ((wins, (0, 255, 0, 255)), ("W", (0, 255, 0, 255)), (" - ", GREY),
                           (losses, RED), ("L", RED), (" - ", GREY), (percent, pct_fill)):
            self.text((x, y), part, "winloss", fill)
            x += self.draw.textbbox((0, 0), part, font=self.fonts["winloss"])[2]

    def winloss_width(self, record) -> int:
        wins, losses, percent, _ = record
        return _width(self.draw, f"{wins}W - {losses}L - {percent}", self.fonts["winloss"])

    # -- teams -------------------------------------------------------------
    def draw_team(self, team_data: dict, *, start_x: int, start_y: int, width: int, buffer: int,
                  flipped: bool) -> None:
        TeamBlock(self, team_data, start_x, start_y, width, buffer, flipped).draw()

    def save(self, output_path) -> None:
        final = Image.alpha_composite(self.background, self.overlay)
        w, h = final.size
        # RGB: the alpha channel is unused and costs a quarter of the file.
        resized = final.resize((int(w * OUTPUT_SCALE), int(h * OUTPUT_SCALE)),
                               resample=Image.Resampling.LANCZOS).convert("RGB")
        try:
            resized.save(output_path, format="PNG", compress_level=1, optimize=False)
        except Exception as e:
            logging.error(f"[Scoreboard] ✗ Failed to save to {output_path}: {e}")
            raise


class TeamBlock:
    """One team's column. Team 2 (flipped) mirrors team 1 around its column."""

    GAP = 30

    def __init__(self, board: Board, team: dict, start_x: int, start_y: int, width: int, buffer: int,
                 flipped: bool):
        self.b = board
        self.team = team
        self.x = start_x
        self.width = width
        self.flipped = flipped
        self.header_y = start_y - 10
        self.squad_diffs = _match_squad_diffs(board.diffs, team) if board.diffs else None
        self.col_x = self._stat_columns(buffer)

    def _stat_columns(self, buffer: int) -> list[int]:
        """x of each stat column (STAT_COLUMNS order); team 2's run right to left."""
        area = int(self.width * 0.32)
        start = self.x + self.width - area + buffer
        cols = [start + int(i * area / len(STAT_COLUMNS)) for i in range(len(STAT_COLUMNS))]
        if self.flipped:
            cols = [self.x + (self.width - (x - self.x)) for x in reversed(cols)]
        return cols

    def draw(self) -> None:
        name_height = self._draw_name_and_points()
        self._draw_comp(self.header_y + name_height + 40)
        self._draw_column_icons()
        y = self.header_y + int(self.b.stat_size * 1.1) + 30 + 60
        for player in sorted(self.team.get("players", []), key=lambda p: int(p.get("score", 0)), reverse=True):
            y += self._draw_player(player, y) + 15

    def _draw_name_and_points(self) -> int:
        b, draw = self.b, self.b.draw
        name = self.team.get("squadron_short") or self.team.get("squadron", "Unknown")
        if b.is_draw:
            fill = YELLOW
        else:
            won = _normalize_squad_key(b.winning_team) in _team_squad_identities(self.team)
            fill = GREEN if won else RED
        total, total_fill = "", GREY
        if self.squad_diffs:
            value = int(self.squad_diffs.get("diff_total", 0))
            total, total_fill = _signed(value), _points_fill(value)

        name_w = _width(draw, name, b.fonts["team"])
        if self.flipped:
            name_x = self.x + self.width - name_w
            pts_x = name_x - self.GAP - _width(draw, total, b.fonts["team"])
        else:
            name_x = self.x
            pts_x = name_x + name_w + self.GAP
        b.text((name_x, self.header_y), name, "team", fill)
        if b.diffs:
            b.text((pts_x, self.header_y), total, "team", total_fill)
        return _height(draw, name, b.fonts["team"])

    def _draw_comp(self, y: int) -> None:
        b = self.b
        counts = count_unit_types([p["vehicle"] for p in self.team.get("players", [])])
        parts = [f"{counts[code]}{code}" for code in COMP_ORDER if counts.get(code, 0) > 0]
        if not parts:
            return
        if self.flipped:
            text = " / ".join(parts)
            right = b.draw.textbbox((0, 0), text, font=b.fonts["comp"])[2]
            b.text((self.x + self.width - 5 - right, y), text, "comp", WHITE)
            return
        x = self.x + 5
        sep_w = b.draw.textbbox((0, 0), "/ ", font=b.fonts["comp"])[2]
        for n, part in enumerate(parts):
            if n:
                b.text((x, y), "/ ", "comp", WHITE)
                x += sep_w + 5
            b.text((x, y), part, "comp", WHITE)
            x += b.draw.textbbox((0, 0), part, font=b.fonts["comp"])[2] + 15

    def _draw_column_icons(self) -> None:
        size = int(self.b.stat_size * 1.1)
        for col, x in zip(STAT_COLUMNS, self.col_x):
            try:
                self.b.paste(load_cached_icon(ICONS_DIR / col.icon, (size, size)), (x - 15, self.header_y + 90))
            except OSError:
                logging.warning(f"[Scoreboard] Missing column icon {col.icon}")

    def _vehicle_icon(self, vehicle: str, size: int) -> Image.Image | None:
        if vehicle == "DISCONNECTED":
            path = ICONS_DIR / "disconnected.png"
        else:
            path = ICONS_DIR / "VEHICLES" / f"{vehicle.lower()}.png"
        for candidate in (path, ICONS_DIR / "not_found.png"):
            try:
                return load_cached_icon(candidate, (size, size))
            except OSError:
                continue
        return None

    def _player_points(self, uid: str):
        """(text, color) of the player's point change, and their current points."""
        if not self.squad_diffs:
            return "", GREY, None
        change = self.squad_diffs.get("points_diff", {}).get(uid)
        current = self.squad_diffs.get("current_points", {}).get(uid)
        if change is None:
            return "???", GREY, current  # tracked team, player missing from the snapshot
        return _signed(change), _points_fill(change), current

    def _draw_player(self, player: dict, y: int) -> int:
        """Draw one player row at `y`. Returns its height."""
        b, draw, fonts = self.b, self.b.draw, self.b.fonts
        body = b.body_size
        pts_text, pts_fill, current = self._player_points(str(player.get("uid")))

        nick = (player.get("fake_nick") or player.get("nick") or "").strip().replace("@live", "").replace("@psn", "")
        vehicle = player.get("vehicle_new", "DISCONNECTED")
        vehicle = apply_vehicle_name_filters(vehicle) if vehicle else "DISCONNECTED"
        nick_w, nick_h = _width(draw, nick, fonts["body"]), _height(draw, nick, fonts["body"])
        vehicle_w, vehicle_h = _width(draw, vehicle, fonts["body"]), _height(draw, vehicle, fonts["body"])

        identity_h = nick_h + 5 + vehicle_h
        row_h = max(identity_h, int(body * 2.70))
        text_y = y + (row_h - identity_h) // 2
        nick_y = text_y - 12
        vehicle_y = text_y + nick_h + 10 - 4
        icon_size = int(body * 3.0)
        icon_y = y + (row_h - int(body * 2.35)) // 2 + 3

        icon_x = self.x + self.width - icon_size - 5 if self.flipped else self.x
        icon = self._vehicle_icon(player.get("vehicle", ""), icon_size)
        if icon:
            b.paste(icon, (icon_x, icon_y))

        if self.flipped:
            nick_x = icon_x - nick_w - 15
            vehicle_x = icon_x - vehicle_w - 15
        else:
            nick_x = vehicle_x = icon_x + icon_size + 15
        b.text((nick_x, nick_y), nick, "body", NICK)

        if b.diffs and current is not None:
            text = f"({current})"
            w, h = _width(draw, text, fonts["small"]), _height(draw, text, fonts["small"])
            x = nick_x - 8 - w if self.flipped else nick_x + nick_w + 8
            b.text((x, text_y + (nick_h - h) // 2 - 12), text, "small", get_pts_color(current))

        dead = int(player.get("deaths", 0)) > 0 or vehicle == "DISCONNECTED"
        b.text((vehicle_x, vehicle_y), vehicle, "body", GREY if dead else WHITE)

        if b.diffs:
            pts_y = y + (row_h - _height(draw, pts_text, fonts["stat"])) // 2
            if self.flipped:
                b.text((self.col_x[-1] + 65, pts_y), pts_text, "stat", pts_fill)
            else:
                b.text((self.col_x[0] - 35, pts_y), pts_text, "stat", pts_fill, anchor="ra")

        for col, x in zip(STAT_COLUMNS, self.col_x):
            try:
                value = int(player.get(col.key, 0))
            except (TypeError, ValueError):
                value = 0
            text = str(value)
            stat_y = y + (row_h - _height(draw, text, fonts["stat"])) // 2
            b.text((x, stat_y), text, "stat", col.color if value > 0 else WHITE)
        return row_h


def _create_scoreboard_sync(match_details, winning_team, team1_details, team2_details, map_file, output_path,
                            bar_color="", diffs=None, WL=None, is_draw=False, level_path=""):
    """Render the scoreboard and write it to `output_path` (CPU-bound; run it in a thread).

    Args:
        match_details: utc_timestamp and session_id; optionally received_unix,
            duration (seconds) and cluster (server region).
        winning_team: Squadron name of the winner.
        team1_details, team2_details: "squadron" and "players"; optionally
            squadron_short, squadron_long and squadron_tagged.
        map_file: Map display name, used for the title.
        bar_color: "win", "loss" or "draw" colors the center line; else white.
        diffs: Squadron point diffs keyed by squadron name; falsy hides points.
        WL: Session win/loss records keyed by squadron name.
        is_draw: Whether the match ended in a draw.
        level_path: Spectra's level path; selects the background.
    """
    board = Board(_load_background(level_path), winning_team=winning_team, diffs=diffs, is_draw=is_draw)
    board.draw_match_info(match_details)
    teams_y = board.draw_title(map_file)

    x_start = 45
    col_width = (board.width - x_start * 2) // 2
    board.draw_separator(x_start + col_width, teams_y, bar_color)
    top = teams_y - 130
    board.draw_team(team1_details, start_x=x_start + 10, start_y=top, width=col_width, buffer=-10, flipped=False)
    board.draw_team(team2_details, start_x=x_start + col_width, start_y=top, width=col_width, buffer=33, flipped=True)

    wl = WL or {}
    center = board.width // 2
    record1 = _winloss(wl, team1_details.get("squadron", "Unknown"))
    if record1:
        board.draw_winloss(center - board.winloss_width(record1) - 30, top - 5, record1)
    record2 = _winloss(wl, team2_details.get("squadron", "Unknown"))
    if record2:
        board.draw_winloss(center + 30, top - 5, record2)
    board.save(output_path)


async def create_scoreboard(match_details, winning_team, team1_details, team2_details, map_file, output_path,
                            bar_color="", diffs=None, WL=None, is_draw=False, level_path=""):
    """Render the scoreboard on a worker thread. Arguments as `_create_scoreboard_sync`."""
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    try:
        await asyncio.to_thread(_create_scoreboard_sync, match_details, winning_team, team1_details,
                                team2_details, map_file, output_path, bar_color, diffs, WL, is_draw, level_path)
    except Exception as e:
        logging.error(f"[Scoreboard] create_scoreboard_sync failed: {e}")
        raise
