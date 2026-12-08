"""Loading the game API backend from SREBOT_PRIVATE_DIR, and the calls without one."""
import sys

import pytest

from bot import config
from bot.services import game_api, game_backend

FAKE_PACKAGE = '''
calls = []

async def leaderboard(start, count):
    calls.append(("leaderboard", start, count))
    return [{"clan_id": 1, "position": 0}]

async def clan_points(clan_name, max_retries, base_wait):
    calls.append(("clan_points", clan_name, max_retries, base_wait))
    return {"7": {"nick": "a", "points": 5}}, 5

async def clan_info(key, key_type, max_retries, base_wait):
    calls.append(("clan_info", key, key_type, max_retries, base_wait))
    return {"tag": "[A]"}

async def player_data(uid, raw):
    calls.append(("player_data", uid, raw))
    return {"userID": uid}
'''


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    game_backend.reset()
    yield
    game_backend.reset()
    sys.modules.pop(game_backend.PACKAGE_NAME, None)


def _private_dir(tmp_path, source=FAKE_PACKAGE):
    package = tmp_path / game_backend.PACKAGE_NAME
    package.mkdir()
    (package / "__init__.py").write_text(source, encoding="utf-8")
    sys.modules.pop(game_backend.PACKAGE_NAME, None)
    return tmp_path


async def test_without_a_private_dir_the_calls_are_unavailable(monkeypatch):
    monkeypatch.setattr(config, "PRIVATE_DIR", "")
    assert not game_backend.available()
    for call in (game_api.obtain_clans_leaderboard(0, 5), game_api.obtain_clan_new_points("A"),
                 game_api.obtain_clan_info_api("A", "clanName"), game_api.obtain_player_data_api("1")):
        with pytest.raises(game_backend.GameApiUnavailable):
            await call


async def test_unavailable_is_a_clan_info_error():
    assert issubclass(game_backend.GameApiUnavailable, game_api.ClanInfoError)


async def test_bad_arguments_fail_before_the_backend(monkeypatch):
    monkeypatch.setattr(config, "PRIVATE_DIR", "")
    with pytest.raises(ValueError):
        await game_api.obtain_clan_new_points(" ")
    with pytest.raises(ValueError):
        await game_api.obtain_clan_info_api("A", "clanSomething")
    with pytest.raises(ValueError):
        await game_api.obtain_player_data_api("")


@pytest.mark.parametrize("source", [None, "async def leaderboard(start, count):\n    return []\n",
                                    "raise ImportError('broken')\n"])
async def test_a_bad_private_dir_is_unavailable(tmp_path, monkeypatch, source):
    path = tmp_path if source is None else _private_dir(tmp_path, source)
    monkeypatch.setattr(config, "PRIVATE_DIR", str(path))
    assert not game_backend.available()


async def test_the_backend_is_loaded_and_called(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PRIVATE_DIR", str(_private_dir(tmp_path)))
    assert game_backend.available()
    assert await game_api.obtain_clans_leaderboard(3, 4) == [{"clan_id": 1, "position": 0}]
    assert await game_api.obtain_clan_new_points("Alpha") == ({"7": {"nick": "a", "points": 5}}, 5)
    assert await game_api.obtain_clan_info_api("12", "clanID", max_retries=2, base_wait=1.0) == {"tag": "[A]"}
    assert await game_api.obtain_player_data_api("9") == {"userID": "9"}
    assert game_backend.backend().calls == [
        ("leaderboard", 3, 4), ("clan_points", "Alpha", 5, 2.0), ("clan_info", "12", "clanID", 2, 1.0),
        ("player_data", "9", False),
    ]
