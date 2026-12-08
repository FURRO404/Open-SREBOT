"""Tools: the squadron rating calculators (/gain-calculator, /loss-calculator)
and player stacks (/stack-create).
"""
import logging
import math
import time
import time as time_module
from pathlib import Path
from typing import List, Optional

import aiosqlite
import discord
from discord import app_commands
from discord.ext import commands

from bot.client import bot
from bot.commands import is_blacklisted, permission_fail, squadron_autocomplete
from bot.config import POINTS_DB_PATH, SQ_BATTLES_DB_PATH, SQUADRONS_DB_PATH, SQUADRONS_JSON_PATH, STACKS_DIR
from bot.services.game_api import ClanInfoError, GameApiUnavailable, obtain_clan_info_api, obtain_clan_new_points
from bot.services.stats import (
    get_current_squadron_placement,
    load_leaderboard_readonly,
    project_consecutive_wins,
    project_rank,
)
from bot.storage.clans import get_guild_squadron
from bot.storage.files import load_json, write_json
from bot.storage.players import get_linked_uid
from bot.storage.usage import collect_command_stats
from bot.text import DEFAULT_FOOTER_CAT, command_locale, esc, guild_lang, t

# ---------------------------------------------------------------------------
# /gain-calculator and /loss-calculator for squadron rating points.
# ---------------------------------------------------------------------------

async def _sq_player_autocomplete(
    interaction: discord.Interaction,
    current: str,
) -> List[discord.app_commands.Choice[str]]:
    """Autocomplete player names from the player_games_hist table, scoped to the selected squadron."""
    sq_short = getattr(interaction.namespace, "squadron_short", "") or ""

    # Resolve squadron to clan_id
    clan_id: Optional[int] = None
    try:
        if sq_short:
            async with aiosqlite.connect(SQUADRONS_DB_PATH) as db:
                async with db.execute(
                    "SELECT clan_id FROM squadrons_data WHERE LOWER(short_name) = ? LIMIT 1",
                    (sq_short.lower(),),
                ) as cur:
                    row = await cur.fetchone()
                    if row:
                        clan_id = row[0]
        else:
            # Try guild default
            guild_id = str(interaction.guild_id) if interaction.guild_id else ""
            try:
                sq_cfg = await load_json(SQUADRONS_JSON_PATH, {})
                sq_short_default = sq_cfg.get(guild_id, {}).get("SQ_ShortHand_Name", "")
                if sq_short_default:
                    async with aiosqlite.connect(SQUADRONS_DB_PATH) as db:
                        async with db.execute(
                            "SELECT clan_id FROM squadrons_data WHERE LOWER(short_name) = ? LIMIT 1",
                            (sq_short_default.lower(),),
                        ) as cur:
                            row = await cur.fetchone()
                            if row:
                                clan_id = row[0]
            except aiosqlite.Error as e:
                logging.warning(f"[TOOLS] squadron id lookup failed: {e}")

        if clan_id is None:
            return []

        async with aiosqlite.connect(SQUADRONS_DB_PATH) as db:
            await db.create_function("ulower", 1, str.lower)
            if not current or len(current) < 1:
                # Show top members by points
                async with db.execute(
                    "SELECT nick FROM squadron_members WHERE clan_id = ? ORDER BY points DESC LIMIT 25",
                    (clan_id,),
                ) as cur:
                    rows = await cur.fetchall()
            else:
                async with db.execute(
                    """
                    SELECT nick FROM squadron_members
                    WHERE clan_id = ? AND ulower(nick) LIKE ulower(?)
                    ORDER BY
                        CASE WHEN ulower(nick) = ulower(?) THEN 0
                             WHEN ulower(nick) LIKE ulower(?) THEN 1
                             ELSE 2
                        END,
                        points DESC
                    LIMIT 25
                    """,
                    (clan_id, f"%{current}%", current, f"{current}%"),
                ) as cur:
                    rows = await cur.fetchall()

        return [
            discord.app_commands.Choice(name=row[0][:100], value=row[0][:100])
            for row in rows
        ]
    except Exception:
        return []


# =============================
#  /gain-calculator COMMAND
# =============================
async def _linked_player_current_sre_points(uid: str) -> Optional[float]:
    """Use a recent stored rating, then verify the player's squadron live."""
    async with aiosqlite.connect(
        f"file:{SQUADRONS_DB_PATH}?mode=ro", uri=True, timeout=30.0
    ) as db:
        async with db.execute(
            """SELECT sm.clan_id, sm.points, sm.updated_at
               FROM squadron_members AS sm
               WHERE sm.uid = ? ORDER BY sm.updated_at DESC LIMIT 5""",
            (str(uid),),
        ) as cursor:
            squadron_rows = await cursor.fetchall()

    if squadron_rows:
        _, cached_points, updated_at = squadron_rows[0]
        if cached_points is not None and updated_at is not None:
            points = float(cached_points)
            if (0 <= points <= 2200 and
                    int(time_module.time()) - int(updated_at) <= 3600):
                return points

    # A player can change squadrons before the member cache catches up. Recent
    # matches and older point snapshots provide other clans to check, but their
    # ratings are only used after the live roster confirms current membership.
    candidates = [(int(updated_at or 0), int(clan_id))
                  for clan_id, _, updated_at in squadron_rows]
    async with aiosqlite.connect(
        f"file:{SQ_BATTLES_DB_PATH}?mode=ro", uri=True, timeout=30.0
    ) as db:
        async with db.execute(
            """SELECT clan_id, MAX(endtime_unix) AS last_game
               FROM player_games_hist
               WHERE UID = ? AND clan_id IS NOT NULL
               GROUP BY clan_id ORDER BY last_game DESC LIMIT 5""",
            (str(uid),),
        ) as cursor:
            candidates.extend((int(last_game or 0), int(clan_id))
                              for clan_id, last_game in await cursor.fetchall())

    if POINTS_DB_PATH.exists():
        async with aiosqlite.connect(
            f"file:{POINTS_DB_PATH}?mode=ro", uri=True, timeout=30.0
        ) as db:
            async with db.execute(
                "SELECT clan_id FROM profile_member_points WHERE uid = ?",
                (str(uid),),
            ) as cursor:
                candidates.extend((0, int(row[0])) for row in await cursor.fetchall())

    seen_clans = set()
    for _, clan_id in sorted(candidates, reverse=True):
        if clan_id in seen_clans:
            continue
        seen_clans.add(clan_id)
        try:
            clan_data = await obtain_clan_info_api(
                str(clan_id), "clanID", max_retries=2, base_wait=1.0
            )
        except (ClanInfoError, ValueError) as exc:
            logging.warning("Could not fetch SRE rating for clan %s: %s", clan_id, exc)
            continue
        if str(uid) not in (clan_data.get("member_uids") or []):
            continue
        raw_points = (clan_data.get("member_points") or {}).get(str(uid), 0)
        try:
            points = float(raw_points)
        except (TypeError, ValueError):
            continue
        if math.isfinite(points):
            return points
    return None


@is_blacklisted()
@app_commands.guild_only()
@bot.tree.command(
    name="gain-calculator",
    description=command_locale("Estimate SRE wins needed to reach a target", "commands.gain_calculator.description"),
)
@app_commands.describe(
    target_points=command_locale("The SRE points you want to reach", "commands.gain_calculator.target_points"),
    current_points=command_locale("Current points, or use your linked player", "commands.gain_calculator.current_points"),
)
async def gain_calculator(
    interaction: discord.Interaction,
    target_points: float,
    current_points: Optional[float] = None,
):
    await collect_command_stats(interaction)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else "en"
    await interaction.response.defer(thinking=True, ephemeral=True)

    if not math.isfinite(target_points) or target_points < 0 or target_points > 2200:
        await interaction.followup.send(t(lang, "points_calc.invalid_range"), ephemeral=True)
        return

    if current_points is None:
        linked_uid = get_linked_uid(interaction.user.id)
        if not linked_uid:
            await interaction.followup.send(t(lang, "points_calc.no_linked_player"), ephemeral=True)
            return
        try:
            current_points = await _linked_player_current_sre_points(linked_uid)
        except Exception:
            logging.exception("Could not load linked SRE rating for UID %s", linked_uid)
        if current_points is None:
            await interaction.followup.send(t(lang, "points_calc.no_live_rating"), ephemeral=True)
            return

    if not math.isfinite(current_points) or current_points < 0 or current_points > 2200:
        await interaction.followup.send(t(lang, "points_calc.invalid_range"), ephemeral=True)
        return

    current_label = f"{current_points:,}".removesuffix(".0")
    if target_points < current_points:
        await interaction.followup.send(
            t(lang, "points_calc.target_below_current", current=current_label), ephemeral=True
        )
        return
    if target_points == current_points:
        await interaction.followup.send(
            t(lang, "points_calc.already_at_target", current=current_label), ephemeral=True
        )
        return

    result = project_consecutive_wins(current_points, target_points)
    target_label = f"{target_points:,}".removesuffix(".0")
    embed = discord.Embed(
        title=t(lang, "points_calc.title"),
        description=t(lang, "points_calc.route", current=current_label, target=target_label),
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name=t(lang, "points_calc.wins_field"),
        value=t(lang, "points_calc.wins_value_one" if result.wins == 1 else "points_calc.wins_value", wins=result.wins),
        inline=False,
    )
    embed.add_field(
        name=t(lang, "points_calc.win_gain_field"),
        value=f"+{result.start_win_gain:.1f} → +{result.target_win_gain:.1f}",
        inline=True,
    )
    embed.add_field(
        name=t(lang, "points_calc.loss_field"),
        value=f"−{result.start_loss:.1f} → −{result.target_loss:.1f}",
        inline=True,
    )
    embed.add_field(
        name=t(lang, "points_calc.win_rate_field", target=target_label),
        value=t(
            lang,
            "points_calc.win_rate_value",
            target=target_label,
            target_rate=f"{result.target_break_even:.1%}",
        ),
        inline=False,
    )
    embed.set_footer(text=f"{DEFAULT_FOOTER_CAT} • {t(lang, 'points_calc.estimate_note')}")
    await interaction.followup.send(embed=embed, ephemeral=True)


@gain_calculator.error
async def gain_calculator_error(interaction, error):
    await permission_fail(interaction, error)


#  /loss-calculator COMMAND
# =============================
@is_blacklisted()
@app_commands.guild_only()
@bot.tree.command(
    name="loss-calculator",
    description=command_locale("Calculate the point loss if players leave a squadron", "commands.loss_calculator.description")
)
@app_commands.describe(
    squadron_short=command_locale("The short name of the squadron", "commands.common.squadron_short"),
    player1=command_locale("Player leaving", "commands.loss_calculator.player1"),
    player2=command_locale("Player leaving (optional)", "commands.loss_calculator.player_optional"),
    player3=command_locale("Player leaving (optional)", "commands.loss_calculator.player_optional"),
    player4=command_locale("Player leaving (optional)", "commands.loss_calculator.player_optional"),
    player5=command_locale("Player leaving (optional)", "commands.loss_calculator.player_optional"),
    player6=command_locale("Player leaving (optional)", "commands.loss_calculator.player_optional"),
    player7=command_locale("Player leaving (optional)", "commands.loss_calculator.player_optional"),
)
@discord.app_commands.autocomplete(
    squadron_short=squadron_autocomplete,
    player1=_sq_player_autocomplete, player2=_sq_player_autocomplete,
    player3=_sq_player_autocomplete, player4=_sq_player_autocomplete,
    player5=_sq_player_autocomplete, player6=_sq_player_autocomplete,
    player7=_sq_player_autocomplete,
)
async def loss_calculator(
    interaction: discord.Interaction,
    player1: str,
    squadron_short: str = "",
    player2: str = "", player3: str = "",
    player4: str = "", player5: str = "",
    player6: str = "", player7: str = "",
):
    """Calculate projected point loss and rank change if players leave a squadron.

    Fetches live squad data, matches player names to UIDs, computes
    effective point contributions using the top-20 rate multiplier,
    and projects the new leaderboard rank after removal.

    Args:
        interaction: The Discord interaction.
        player1: Required player name leaving the squadron.
        squadron_short: Short name of the squadron (falls back to guild default).
        player2-player7: Optional additional player names leaving.
    """
    await collect_command_stats(interaction)
    await interaction.response.defer(ephemeral=True)
    lang = await guild_lang(interaction.guild.id) if interaction.guild else 'en'

    try:
        clan = await get_guild_squadron(interaction.guild_id, squadron_short, lang)
    except ValueError as e:
        return await interaction.followup.send(str(e), ephemeral=True)

    squadron_name = clan["long_name"]
    squadron_short_key = clan["short_name"]

    # --- Fetch live squad data ---
    try:
        sq_data, sq_total = await obtain_clan_new_points(squadron_name)
    except GameApiUnavailable:
        raise
    except Exception as e:
        await interaction.followup.send(t(lang, "loss_calc.fetch_failed", error=str(e)), ephemeral=True)
        return

    if not sq_data or sq_total <= 0:
        await interaction.followup.send(t(lang, "loss_calc.no_point_data"), ephemeral=True)
        return

    sorted_players = sorted(sq_data.items(), key=lambda kv: kv[1]["points"], reverse=True)

    # --- Match provided player names to UIDs in sq_data ---
    player_names = [p for p in [player1, player2, player3, player4, player5, player6, player7] if p]
    selected_ids: list[str] = []
    not_found: list[str] = []

    nick_to_uid = {d["nick"].lower(): uid for uid, d in sq_data.items()}
    for name in player_names:
        uid = nick_to_uid.get(name.lower())
        if uid and uid not in selected_ids:
            selected_ids.append(uid)
        else:
            # Fuzzy fallback: partial match
            matches = [u for nick, u in nick_to_uid.items() if name.lower() in nick]
            if len(matches) == 1 and matches[0] not in selected_ids:
                selected_ids.append(matches[0])
            elif not uid:
                not_found.append(name)

    if not selected_ids:
        await interaction.followup.send(
            t(lang, "loss_calc.no_matching_players", squadron=esc(squadron_name)), ephemeral=True)
        return

    # --- Compute rate_x and loss ---
    TOP_N = 20
    top20_sum = sum(d["points"] for _, d in sorted_players[:TOP_N])
    other_sum = sum(d["points"] for _, d in sorted_players[TOP_N:])
    rate_x = (sq_total - top20_sum) / other_sum if other_sum > 0 else 0.0

    total_eff = 0.0
    for pid in selected_ids:
        raw = sq_data[pid]["points"]
        idx = next(i for i, (p, _) in enumerate(sorted_players) if p == pid)
        eff = raw if idx < TOP_N else raw * rate_x
        total_eff += eff

    remaining = [(pid, d) for pid, d in sorted_players if pid not in selected_ids]
    new_top20 = sum(d["points"] for _, d in remaining[:TOP_N])
    new_other = sum(d["points"] for _, d in remaining[TOP_N:])
    new_total = new_top20 + rate_x * new_other
    real_loss = sq_total - new_total

    # --- Leaderboard projection ---
    current_rank, current_rating = await get_current_squadron_placement(squadron_name, squadron_short_key)
    _, ratings_desc = await load_leaderboard_readonly(SQUADRONS_DB_PATH)

    # --- Build embed ---
    e = discord.Embed(
        title=t(lang, "loss_calc.title", squadron=esc(squadron_name)),
        color=discord.Color.blurple(),
    )
    e.add_field(
        name=t(lang, "loss_calc.players_leaving_field"),
        value=", ".join(
            f"{esc(sq_data[p]['nick'])} ({sq_data[p]['points']} pts)" for p in selected_ids
        ),
        inline=False,
    )
    e.add_field(name=t(lang, "loss_calc.share_of_total_field"), value=f"{(total_eff / sq_total * 100):.3f}%", inline=True)
    e.add_field(name=t(lang, "loss_calc.points_lost_real_field"), value=f"{real_loss:.1f}", inline=True)
    e.add_field(name=t(lang, "loss_calc.points_lost_raw_field"), value=f"{total_eff:.1f}", inline=True)

    if current_rating is not None and current_rank is not None:
        projected_rating = max(0.0, current_rating - real_loss)
        # Exclude our own rating so we rank against other squadrons only
        other_ratings = [r for i, r in enumerate(ratings_desc) if i != current_rank - 1]
        projected_rank = project_rank(other_ratings, projected_rating)
        positions_lost = max(0, projected_rank - current_rank)
        e.add_field(name=t(lang, "loss_calc.squadron_rating_field"), value=f"{current_rating:.0f} -> {projected_rating:.0f}", inline=True)
        e.add_field(name=t(lang, "loss_calc.squadron_position_field"), value=f"#{current_rank} -> #{projected_rank}", inline=True)
        e.add_field(name=t(lang, "loss_calc.positions_lost_field"), value=str(positions_lost), inline=True)

    if not_found:
        e.set_footer(text=t(lang, "loss_calc.not_found_footer", players=", ".join(not_found)))

    await interaction.followup.send(embed=e, ephemeral=True)


@loss_calculator.error
async def loss_calculator_error(interaction, error):
    await permission_fail(interaction, error)


# ---------------------------------------------------------------------------
# Player stacks: a leader posts a stack embed, players join or leave with a button,
# the leader can ping the members or disband the stack.
# ---------------------------------------------------------------------------

MAX_MEMBERS = 8


def get_stack_path(guild_id: str, leader_discord_id: str) -> Path:
    """Return the path of a stack's JSON file."""
    return STACKS_DIR / f"{guild_id}-{leader_discord_id}.json"


async def load_stack(guild_id: str, leader_discord_id: str) -> dict | None:
    """Load a stack, or None if it does not exist."""
    path = get_stack_path(guild_id, leader_discord_id)
    if not path.exists():
        return None
    data = await load_json(path, None)
    return data if data else None


async def save_stack(data: dict) -> bool:
    """Write a stack to its JSON file."""
    STACKS_DIR.mkdir(parents=True, exist_ok=True)
    return await write_json(get_stack_path(data["guild_id"], data["leader_discord_id"]), data)


def build_stack_embed(data: dict, lang: str = "en") -> discord.Embed:
    """Build the public stack embed: title and member list with vehicles."""
    members = data.get("members", [])
    embed = discord.Embed(
        title=data.get("name") or t(lang, "stacks.stack_title", leader=data["leader_nick"]),
        color=discord.Color.blurple(),
    )
    lines = []
    for m in members:
        star = "  (⭐)" if m["discord_id"] == data["leader_discord_id"] else ""
        lines.append(f"{esc(m['nick'])} — {esc(m['vehicle'])}{star}")
    embed.add_field(
        name=t(lang, "stacks.members_field", count=len(members), max=MAX_MEMBERS),
        value="\n".join(lines) or t(lang, "stacks.no_members"),
        inline=False,
    )
    embed.set_footer(text=DEFAULT_FOOTER_CAT)
    return embed


def _closed_embed(lang: str, kind: str) -> discord.Embed:
    """Embed shown on a stack message after it is disbanded or expires."""
    embed = discord.Embed(
        title=t(lang, f"stacks.{kind}_title"),
        description=t(lang, f"stacks.{kind}_desc"),
        color=discord.Color.dark_red() if kind == "disbanded" else discord.Color.dark_grey(),
    )
    embed.set_footer(text=DEFAULT_FOOTER_CAT)
    return embed


class JoinStackModal(discord.ui.Modal, title="Join Stack"):
    """Asks for the vehicle the player brings and adds them to the stack."""

    vehicle_input = discord.ui.TextInput(label="What will you play?", max_length=100, required=True)

    def __init__(self, stack_view: "StackView"):
        super().__init__()
        self.stack_view = stack_view
        lang = stack_view.lang
        self.title = t(lang, "stacks.join_modal_title")
        self.vehicle_input.label = t(lang, "stacks.join_vehicle_label")
        self.vehicle_input.placeholder = t(lang, "stacks.join_vehicle_placeholder")

    async def on_submit(self, interaction: discord.Interaction) -> None:
        view = self.stack_view
        lang = view.lang
        data = await view.current()
        if data is None:
            await interaction.response.send_message(t(lang, "stacks.no_longer_exists"), ephemeral=True)
            return
        user_id = str(interaction.user.id)
        if any(m["discord_id"] == user_id for m in data["members"]):
            await interaction.response.send_message(t(lang, "stacks.already_member"), ephemeral=True)
            return
        if len(data["members"]) >= MAX_MEMBERS:
            await interaction.response.send_message(t(lang, "stacks.stack_full", max=MAX_MEMBERS), ephemeral=True)
            return
        data["members"].append({
            "discord_id": user_id,
            "nick": interaction.user.display_name,
            "vehicle": self.vehicle_input.value.strip(),
        })
        await save_stack(data)
        await view.refresh(data)
        await interaction.response.send_message(t(lang, "stacks.joined"), ephemeral=True)


class DisbandConfirmView(discord.ui.View):
    """Ephemeral Yes/Cancel prompt before the leader disbands a stack."""

    def __init__(self, stack_view: "StackView"):
        super().__init__(timeout=30)
        self.stack_view = stack_view
        self.lang = stack_view.lang
        self.confirm.label = t(self.lang, "buttons.yes_disband")
        self.cancel.label = t(self.lang, "buttons.cancel")

    @discord.ui.button(label="Yes, Disband", style=discord.ButtonStyle.red)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content=t(self.lang, "stacks.stack_disbanded"), view=None)
        view = self.stack_view
        if await view.current() is not None:
            get_stack_path(view.guild_id, view.leader_discord_id).unlink(missing_ok=True)
        if view.message:
            await view.message.edit(embed=_closed_embed(self.lang, "disbanded"), view=None)
        view.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.grey)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.edit_message(content=t(self.lang, "stacks.cancelled"), view=None)


class StackView(discord.ui.View):
    """Buttons on the public stack message: Join, Leave, Ping, Disband.

    Times out after 8 hours, which deletes the stack.
    """

    def __init__(self, guild_id: str, leader_discord_id: str, lang: str = "en"):
        super().__init__(timeout=28800)
        self.guild_id = guild_id
        self.leader_discord_id = leader_discord_id
        self.lang = lang
        self.message: discord.Message | None = None
        self.join_btn.label = t(lang, "buttons.join_stack")
        self.leave_btn.label = t(lang, "buttons.leave_stack")
        self.ping_btn.label = t(lang, "buttons.ping_members")
        self.disband_btn.label = t(lang, "buttons.disband_stack")

    async def current(self) -> dict | None:
        """The stack this message shows, or None once it is gone or replaced by a newer stack."""
        data = await load_stack(self.guild_id, self.leader_discord_id)
        if data is None or (self.message and data.get("message_id") != str(self.message.id)):
            return None
        return data

    async def refresh(self, data: dict) -> None:
        if self.message is not None:
            await self.message.edit(embed=build_stack_embed(data, lang=self.lang), view=self)

    async def _leader_only(self, interaction: discord.Interaction, key: str) -> bool:
        if str(interaction.user.id) == self.leader_discord_id:
            return True
        await interaction.response.send_message(t(self.lang, key), ephemeral=True)
        return False

    @discord.ui.button(label="Join", style=discord.ButtonStyle.green)
    async def join_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if await self.current() is None:
            await interaction.response.send_message(t(self.lang, "stacks.no_longer_exists"), ephemeral=True)
            return
        await interaction.response.send_modal(JoinStackModal(self))

    @discord.ui.button(label="Leave", style=discord.ButtonStyle.grey)
    async def leave_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        user_id = str(interaction.user.id)
        if user_id == self.leader_discord_id:
            await interaction.response.send_message(t(self.lang, "stacks.leader_cannot_leave"), ephemeral=True)
            return
        data = await self.current()
        if data is None:
            await interaction.response.send_message(t(self.lang, "stacks.no_longer_exists"), ephemeral=True)
            return
        if not any(m["discord_id"] == user_id for m in data["members"]):
            await interaction.response.send_message(t(self.lang, "stacks.not_member"), ephemeral=True)
            return
        data["members"] = [m for m in data["members"] if m["discord_id"] != user_id]
        await save_stack(data)
        await self.refresh(data)
        await interaction.response.send_message(t(self.lang, "stacks.left_stack"), ephemeral=True)

    @discord.ui.button(label="Ping Members", style=discord.ButtonStyle.blurple)
    async def ping_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._leader_only(interaction, "stacks.leader_only_manage"):
            return
        data = await self.current()
        if data is None:
            await interaction.response.send_message(t(self.lang, "stacks.no_longer_exists"), ephemeral=True)
            return
        targets = [m["discord_id"] for m in data["members"] if m["discord_id"] != self.leader_discord_id]
        if not targets:
            await interaction.response.send_message(t(self.lang, "stacks.no_one_to_ping"), ephemeral=True)
            return
        stack_name = data.get("name") or t(self.lang, "stacks.stack_title", leader=data["leader_nick"])
        footer = t(self.lang, "stacks.ping_footer", leader=esc(data["leader_nick"]), stack=esc(stack_name))
        await interaction.response.send_message(t(self.lang, "stacks.pinged"), ephemeral=True)
        await interaction.channel.send(" ".join(f"<@{uid}>" for uid in targets) + f"\n-# {footer}")  # type: ignore[union-attr]

    @discord.ui.button(label="Disband Stack", style=discord.ButtonStyle.red)
    async def disband_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._leader_only(interaction, "stacks.leader_only_disband"):
            return
        await interaction.response.send_message(
            t(self.lang, "stacks.confirm_disband"), view=DisbandConfirmView(self), ephemeral=True
        )

    async def on_timeout(self) -> None:
        if await self.current() is not None:
            get_stack_path(self.guild_id, self.leader_discord_id).unlink(missing_ok=True)
        if self.message is None:
            return
        try:
            await self.message.edit(embed=_closed_embed(self.lang, "expired"), view=None)
        except discord.HTTPException:
            pass


def register_stack_commands(bot: commands.Bot) -> None:
    """Register /stack-create on the bot."""

    @is_blacklisted()
    @app_commands.guild_only()
    @bot.tree.command(name="stack-create", description=command_locale("Create a new player stack", "commands.stack_create.description"))
    @app_commands.describe(vehicle=command_locale("What vehicle will you start with?", "commands.stack_create.vehicle"))
    async def stack_create(interaction: discord.Interaction, vehicle: str) -> None:
        """Post a new stack; a stack the user already leads in this server is replaced."""
        await collect_command_stats(interaction)
        await interaction.response.defer(ephemeral=False)

        guild_id = str(interaction.guild_id)
        lang = await guild_lang(interaction.guild_id) if interaction.guild_id else "en"
        leader_id = str(interaction.user.id)
        nick = interaction.user.display_name
        vehicle = vehicle.strip()

        data = {
            "guild_id": guild_id,
            "leader_discord_id": leader_id,
            "leader_nick": nick,
            "leader_vehicle": vehicle,
            "channel_id": str(interaction.channel_id),
            "message_id": None,
            "name": None,
            "created_at": int(time.time()),
            "members": [{"discord_id": leader_id, "nick": nick, "vehicle": vehicle}],
            "requesters": [],
        }
        view = StackView(guild_id, leader_id, lang=lang)
        msg = await interaction.followup.send(embed=build_stack_embed(data, lang=lang), view=view, wait=True)
        view.message = msg
        data["message_id"] = str(msg.id)
        await save_stack(data)

    @stack_create.error
    async def stack_create_error(interaction: discord.Interaction, error: Exception) -> None:
        await permission_fail(interaction, error)
