"""
Tests that every user-facing locale key exists in all locale files and that
the placeholders agree with English.

Usage:
    pytest tests/test_locale_keys.py
"""
import re

from bot.text import _load_locales, _locales, t

_load_locales()
LANGS = sorted(_locales)

# Keys added when the hard-coded English footers and menu strings were removed.
NEW_KEYS = {
    "common.footer_page":        {"page": 1, "total": 3},
    "analytics.footer_maps":     {"page": 1, "total": 3, "count": 45},
    "analytics.footer_players":  {"page": 1, "total": 3, "count": 45},
    "analytics.footer_opponents": {"count": 12},
    "autolog.reports_option": {},
    "autolog.reports_option_desc": {},
    "autolog.channel_parse_error": {},
    "match.game_label": {},
    "match.unknown_map": {},
    "match.unknown_time": {},
    "stacks.joined": {},
    "stacks.not_member": {},
    "stacks.leader_cannot_leave": {},
    "buttons.join_stack": {},
    "buttons.leave_stack": {},
    "setup.guide_title": {},
    "setup.guide_squadron": {"status": "x"},
    "setup.guide_logs": {},
    "setup.guide_manage": {"count": 2},
    "setup.guide_diagnose": {},
    "commands.autolog_management.description": {},
}

PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")


def _raw(lang, key):
    val = _locales[lang]
    for part in key.split("."):
        if not isinstance(val, dict):
            return None
        val = val.get(part)
    return val


def test_every_locale_file_defines_each_new_key():
    missing = [
        f"{lang}:{key}"
        for key in NEW_KEYS
        for lang in LANGS
        if _raw(lang, key) is None
    ]
    assert not missing, f"missing keys: {missing}"


def test_each_translation_uses_the_same_placeholders_as_english():
    wrong = []
    for key in NEW_KEYS:
        expected = set(PLACEHOLDER_RE.findall(_raw("en", key)))
        for lang in LANGS:
            found = set(PLACEHOLDER_RE.findall(_raw(lang, key)))
            if found != expected:
                wrong.append(f"{lang}:{key} has {sorted(found)}, en has {sorted(expected)}")
    assert not wrong, wrong


def test_each_key_formats_without_leaving_a_placeholder():
    leftover = []
    for key, kwargs in NEW_KEYS.items():
        for lang in LANGS:
            out = t(lang, key, **kwargs)
            if out == key or PLACEHOLDER_RE.search(out):
                leftover.append(f"{lang}:{key} -> {out!r}")
    assert not leftover, leftover


def _run():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print(f"ok  {fn.__name__}")
    print(f"\nALL {len(fns)} TESTS PASSED ({len(LANGS)} locales: {', '.join(LANGS)})")


if __name__ == "__main__":
    _run()
