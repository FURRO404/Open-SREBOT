"""The /autolog-management views: paging, the type choices and the entry view."""
from types import SimpleNamespace

import discord

from bot.commands import admin


def _options(n):
    return [discord.SelectOption(label=f"sq{i}", value=str(i)) for i in range(n)]


async def _noop(interaction, value):
    return None


async def test_one_page_has_no_buttons():
    view = admin.PagedSelectView(_options(25), _noop, "pick")
    assert view.pages == 1
    assert [type(c) for c in view.children] == [discord.ui.Select]


async def test_pages_turn_and_stop_at_the_ends():
    view = admin.PagedSelectView(_options(60), _noop, "pick", page_placeholder="autolog.select_squadron_page_placeholder")
    assert view.pages == 3
    select, prev_btn, next_btn = view.children
    assert len(select.options) == 25

    edited = []
    interaction = SimpleNamespace(response=SimpleNamespace(edit_message=_record(edited)))
    for _ in range(5):
        await next_btn.callback(interaction)
        select, prev_btn, next_btn = view.children
    assert view.page == 2
    assert [o.value for o in select.options] == [str(i) for i in range(50, 60)]
    await prev_btn.callback(interaction)
    assert view.page == 1


def _record(sink):
    async def edit_message(**kw):
        sink.append(kw)
    return edit_message


async def test_type_choices_use_fixed_values_in_every_language():
    for lang in ("en", "es", "ru"):
        select = admin.notif_type_view(lang).children[0]
        assert [o.value for o in select.options] == ["Logs", "Points", "Reports"]


def test_channel_id_reads_every_stored_form():
    assert admin._channel_id("<#123456789012345678>") == 123456789012345678
    assert admin._channel_id("<#DISABLED-123456789012345678>") == 123456789012345678
    assert admin._channel_id("123456789012345678") == 123456789012345678
    assert admin._channel_id("") is None


async def test_entry_view_labels_follow_the_state():
    assert admin.EntryView(1, "Logs", "x", "<#DISABLED-1>").toggle.label == "Enable"
    assert admin.EntryView(1, "Logs", "x", "<#1>").toggle.label == "Disable"


def _perms(ok):
    return SimpleNamespace(view_channel=True, send_messages=True, attach_files=ok,
                           embed_links=True, read_message_history=True)


async def test_diagnose_report_checks_every_enabled_route(monkeypatch):
    good = SimpleNamespace(id=111111111111111111, permissions_for=lambda m: _perms(True))
    bad = SimpleNamespace(id=222222222222222222, permissions_for=lambda m: _perms(False))
    channels = {good.id: good, bad.id: bad}
    guild = SimpleNamespace(id=1, me=object(), get_channel=channels.get)
    prefs = {
        "42": {"Short": "ABC", "Long": "Alpha", "Logs": f"<#{good.id}>", "Points": f"<#{bad.id}>",
               "Leave": f"<#DISABLED-{good.id}>"},
        "Global": {"Leaderboard": "<#333333333333333333>"},
    }

    async def load_prefs(gid):
        return prefs

    async def load_json(path, default):
        return {}

    monkeypatch.setattr(admin, "load_guild_preferences", load_prefs)
    monkeypatch.setattr(admin, "load_json", load_json)
    text = (await admin.diagnose_report(guild, "en", good)).description
    assert f"✅ Logs: `ABC - Alpha` (`42`) -> <#{good.id}>" in text
    assert "❌ Points" in text and "missing Attach Files" in text
    assert "Leave" not in text
    assert "❌ Leaderboard: `Global` -> <#333333333333333333> (channel not found)" in text
