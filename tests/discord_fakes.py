"""Stand-ins for the Discord objects a command callback touches.

The fakes subclass the real discord.py classes (so `isinstance` checks in the
bot pass) but skip their constructors and keep every call in a `Transcript`
instead of talking to Discord. `transcript.events` is a list of
`(action, payload)`; payloads hold plain data (embed dicts, component
summaries, file hashes) so tests can compare them.
"""
from __future__ import annotations

import hashlib
import io
import itertools
from dataclasses import dataclass, field
from typing import Any

import discord

_ids = itertools.count(400000000000000001)


def _file_summary(f: discord.File) -> dict:
    fp = f.fp
    pos = fp.tell()
    fp.seek(0)
    data = fp.read()
    fp.seek(pos)
    info = {"filename": f.filename, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        from PIL import Image

        with Image.open(io.BytesIO(data)) as im:
            info["size"] = im.size
    return info


def _view_summary(view: discord.ui.View | None) -> list[dict] | None:
    if view is None:
        return None
    out = []
    for item in view.children:
        entry = {"type": type(item).__name__}
        for attr in ("label", "custom_id", "url", "placeholder", "disabled"):
            value = getattr(item, attr, None)
            if value not in (None, ""):
                entry[attr] = value
        options = getattr(item, "options", None)
        if options:
            entry["options"] = [o.label for o in options]
        out.append(entry)
    return out


def summarize(kwargs: dict) -> dict:
    """Message kwargs as plain data."""
    out: dict[str, Any] = {}
    for key, value in kwargs.items():
        if key == "embed" and value is not None:
            out["embeds"] = [value.to_dict()]
        elif key == "embeds" and value:
            out["embeds"] = [e.to_dict() for e in value]
        elif key == "file" and value is not None:
            out["files"] = [_file_summary(value)]
        elif key == "files" and value:
            out["files"] = [_file_summary(f) for f in value]
        elif key == "attachments" and value:
            out["files"] = [_file_summary(f) for f in value if isinstance(f, discord.File)]
        elif key == "view":
            out["view"] = _view_summary(value) if value is not discord.utils.MISSING else None
        elif key in ("content", "ephemeral", "thinking"):
            if value is not None and value is not discord.utils.MISSING:
                out[key] = value
        elif key == "modal":
            out["modal"] = {"title": value.title, "items": [getattr(i, "label", None) for i in value.children]}
    return out


@dataclass
class Transcript:
    events: list[tuple[str, dict]] = field(default_factory=list)
    last_view: discord.ui.View | None = None
    last_modal: discord.ui.Modal | None = None

    def add(self, action: str, kwargs: dict) -> None:
        view = kwargs.get("view")
        if isinstance(view, discord.ui.View):
            self.last_view = view
        self.events.append((action, summarize(kwargs)))

    def embeds(self) -> list[dict]:
        return [e for _, p in self.events for e in p.get("embeds", [])]

    def files(self) -> list[dict]:
        return [f for _, p in self.events for f in p.get("files", [])]

    def text(self) -> str:
        """Every visible string, for loose assertions."""
        parts = []
        for _, p in self.events:
            parts.append(p.get("content") or "")
            for e in p.get("embeds", []):
                parts += [e.get("title", ""), e.get("description", "")]
                parts += [f"{f['name']} {f['value']}" for f in e.get("fields", [])]
                parts.append((e.get("footer") or {}).get("text", ""))
        return "\n".join(x for x in parts if x)


class FakeMessage(discord.Message):
    def __init__(self, transcript: Transcript, channel=None, *, content=None, embeds=None, author=None):
        self._t = transcript
        self.id = next(_ids)
        self.channel = channel
        self.content = content or ""
        self.embeds = list(embeds or [])
        self.attachments = []
        self.author = author
        self.guild = getattr(channel, "guild", None)
        self.jump_url_value = f"https://discord.com/channels/0/0/{self.id}"

    @property
    def jump_url(self):
        return self.jump_url_value

    async def edit(self, **kwargs):
        self._t.add("message.edit", kwargs)
        return self

    async def delete(self, **kwargs):
        self._t.add("message.delete", {})

    async def add_reaction(self, emoji):
        self._t.add("message.react", {"content": str(emoji)})

    async def pin(self, **kwargs):
        self._t.add("message.pin", {})

    async def reply(self, content=None, **kwargs):
        kwargs["content"] = content
        self._t.add("message.reply", kwargs)
        return FakeMessage(self._t, self.channel)


class FakePermissions(discord.Permissions):
    pass


class FakeRole(discord.Role):
    def __init__(self, guild, role_id, name="@everyone"):
        self.id = role_id
        self.name = name
        self.guild = guild

    @property
    def mention(self):
        return f"<@&{self.id}>"


class FakeTextChannel(discord.TextChannel):
    def __init__(self, transcript: Transcript, guild, channel_id: int, name: str = "general", *,
                 can_send: bool = True):
        self._t = transcript
        self.id = channel_id
        self.name = name
        self.guild = guild
        self.category_id = None
        self._state = None
        self._overwrites = []
        self.position = 0
        self.nsfw = False
        self.topic = None
        self._can_send = can_send
        self.sent: list[dict] = []

    def permissions_for(self, obj):
        if self._can_send:
            return discord.Permissions.all()
        return discord.Permissions.none()

    async def send(self, content=None, **kwargs):
        kwargs["content"] = content
        self._t.add(f"channel[{self.name}].send", kwargs)
        if not self._can_send:
            raise discord.Forbidden(_FakeResponse(403), "Missing Permissions")
        return FakeMessage(self._t, self, content=content, embeds=[kwargs["embed"]] if kwargs.get("embed") else None)

    async def fetch_message(self, message_id):
        return FakeMessage(self._t, self)

    def history(self, **kwargs):
        async def gen():
            if False:
                yield None
        return gen()


class _FakeResponse:
    def __init__(self, status):
        self.status = status
        self.reason = "fake"


class FakeUser(discord.User):
    def __init__(self, user_id: int, name: str = "tester"):
        self.id = user_id
        self.name = name
        self.global_name = name
        self.discriminator = "0"
        self.bot = False
        self._avatar = None
        self._banner = None
        self._accent_colour = None
        self._public_flags = 0
        self._avatar_decoration_data = None
        self._primary_guild = None
        self._state = None

    @property
    def display_avatar(self):
        return _FakeAsset(self.id)

    @property
    def avatar(self):
        return _FakeAsset(self.id)

    async def send(self, content=None, **kwargs):
        return None


class _FakeAsset:
    def __init__(self, key):
        self.url = f"https://cdn.example.invalid/avatars/{key}.png"

    def __str__(self):
        return self.url


class FakeMember(discord.Member):
    def __init__(self, guild, user_id: int, name: str = "tester", *, admin: bool = False):
        self._user = FakeUser(user_id, name)
        self.guild = guild
        self.nick = None
        self._roles = discord.utils.SnowflakeList([])
        self._admin = admin
        self.joined_at = None
        self.premium_since = None
        self.pending = False
        self.timed_out_until = None
        self._permissions = None
        self._flags = 0
        self._avatar = None
        self._banner = None
        self._avatar_decoration_data = None
        self._state = None
        self.activities = ()
        self._client_status = None

    @property
    def guild_permissions(self):
        return discord.Permissions.all() if self._admin else discord.Permissions(send_messages=True)

    @property
    def roles(self):
        return [self.guild.default_role]

    @property
    def top_role(self):
        return self.guild.default_role

    @property
    def display_avatar(self):
        return self._user.display_avatar

    @property
    def avatar(self):
        return self._user.avatar

    @property
    def voice(self):
        return None

    def permissions_in(self, channel):
        return self.guild_permissions

    async def send(self, content=None, **kwargs):
        return None


class FakeGuild(discord.Guild):
    def __init__(self, transcript: Transcript, guild_id: int, name: str = "Test Server",
                 channel_ids: tuple[int, ...] = (), locale: str = "en-US"):
        self._t = transcript
        self.id = guild_id
        self.name = name
        self.preferred_locale = discord.Locale(locale)
        self.owner_id = 1
        self._channels = {}
        self._members = {}
        self._roles = {}
        self._threads = {}
        self._member_count = 0
        self._icon = None
        self.unavailable = False
        self._default_role = FakeRole(self, guild_id)
        for n, cid in enumerate(channel_ids):
            self._channels[cid] = FakeTextChannel(transcript, self, cid, f"channel-{n + 1}")
        self._me = None

    @property
    def me(self):
        return self._me

    @property
    def default_role(self):
        return self._default_role

    @property
    def icon(self):
        return None

    @property
    def member_count(self):
        return len(self._members)

    @property
    def text_channels(self):
        return list(self._channels.values())

    @property
    def channels(self):
        return list(self._channels.values())

    def get_channel(self, channel_id):
        return self._channels.get(channel_id)

    def _resolve_channel(self, channel_id):
        return self._channels.get(channel_id)

    def get_channel_or_thread(self, channel_id):
        return self._channels.get(channel_id)

    def get_member(self, user_id):
        return self._members.get(user_id)

    @property
    def members(self):
        return list(self._members.values())

    def add_member(self, member):
        self._members[member.id] = member
        return member

    async def fetch_member(self, user_id):
        member = self._members.get(user_id)
        if member is None:
            raise discord.NotFound(_FakeResponse(404), "Unknown Member")
        return member


class FakeInteractionResponse:
    def __init__(self, interaction):
        self._i = interaction
        self._done = False

    def is_done(self):
        return self._done

    def _mark(self):
        if self._done:
            raise discord.InteractionResponded(self._i)
        self._done = True

    async def send_message(self, content=None, **kwargs):
        self._mark()
        kwargs["content"] = content
        self._i.transcript.add("response.send_message", kwargs)

    async def defer(self, *, ephemeral=False, thinking=False):
        self._mark()
        self._i.transcript.add("response.defer", {"ephemeral": ephemeral})

    async def edit_message(self, **kwargs):
        self._mark()
        self._i.transcript.add("response.edit_message", kwargs)

    async def send_modal(self, modal):
        self._mark()
        self._i.transcript.last_modal = modal
        self._i.transcript.add("response.send_modal", {"modal": modal})

    async def autocomplete(self, choices):
        self._mark()
        self._i.transcript.add("response.autocomplete", {"content": [c.value for c in choices]})


class FakeWebhook:
    def __init__(self, interaction):
        self._i = interaction

    async def send(self, content=None, **kwargs):
        kwargs["content"] = content
        self._i.transcript.add("followup.send", kwargs)
        return FakeMessage(self._i.transcript, self._i.channel, content=content)

    async def edit_message(self, message_id, **kwargs):
        self._i.transcript.add("followup.edit_message", kwargs)
        return FakeMessage(self._i.transcript, self._i.channel)


class FakeInteraction:
    """What a slash command, a button or a select callback receives."""

    def __init__(self, bot, *, guild=None, user=None, channel=None, transcript=None, locale="en-US",
                 command=None, message=None, data=None):
        self.transcript = transcript or Transcript()
        self.client = bot
        self.guild = guild
        self.guild_id = guild.id if guild else None
        self.user = user
        self.channel = channel
        self.channel_id = channel.id if channel else None
        self.locale = discord.Locale(locale)
        self.guild_locale = discord.Locale(locale)
        self.extras: dict = {}
        self.command = command
        self.message = message
        self.data = data or {}
        self.id = next(_ids)
        self.type = discord.InteractionType.application_command
        self.response = FakeInteractionResponse(self)
        self.followup = FakeWebhook(self)
        self.permissions = discord.Permissions.all()
        self.app_permissions = discord.Permissions.all()
        self.namespace = discord.app_commands.Namespace.__new__(discord.app_commands.Namespace)
        self.created_at = discord.utils.utcnow()

    async def edit_original_response(self, **kwargs):
        self.transcript.add("edit_original_response", kwargs)
        return FakeMessage(self.transcript, self.channel)

    async def original_response(self):
        return FakeMessage(self.transcript, self.channel)

    async def delete_original_response(self):
        self.transcript.add("delete_original_response", {})

    def is_expired(self):
        return False

    async def translate(self, string, **kwargs):
        return str(string)


class World:
    """The fake guilds and users a test talks to the bot through."""

    def __init__(self, bot, *, guild_id: int, channel_ids: tuple[int, ...], admin_id: int, member_id: int,
                 owner_id: int, other_guild_id: int, blacklisted_id: int | None = None):
        self.bot = bot
        self.transcript = Transcript()
        self.guild = FakeGuild(self.transcript, guild_id, "Test Server", channel_ids)
        self.other_guild = FakeGuild(self.transcript, other_guild_id, "Other Server", (), locale="de")
        self.admin = self.guild.add_member(FakeMember(self.guild, admin_id, "admin", admin=True))
        self.member = self.guild.add_member(FakeMember(self.guild, member_id, "member"))
        self.owner = self.guild.add_member(FakeMember(self.guild, owner_id, "owner"))
        if blacklisted_id:
            self.blacklisted = self.guild.add_member(FakeMember(self.guild, blacklisted_id, "blocked"))
        me = FakeMember(self.guild, 1, "SREBOT", admin=True)
        self.guild._me = me
        self.other_guild._me = me
        state = bot._connection
        state._guilds = {self.guild.id: self.guild, self.other_guild.id: self.other_guild}
        state.user = me._user
        self.channel = self.guild.text_channels[0]

    def interaction(self, user=None, *, guild=..., channel=None, command=None, locale="en-US") -> FakeInteraction:
        guild = self.guild if guild is ... else guild
        return FakeInteraction(self.bot, guild=guild, user=user or self.member,
                               channel=channel or (self.channel if guild is self.guild else None),
                               command=command, locale=locale)
