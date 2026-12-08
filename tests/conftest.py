# Tests run with pytest from the repo root, or as plain scripts.
# pytest-asyncio is not a dependency: each async test gets its own event loop.
import asyncio
import inspect
import os
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
# bot.config reads the storage root once, at import. Every test runs on a
# fresh temp dir, never on a storage volume named in the environment or .env.
os.environ["STORAGE_VOL_PATH"] = tempfile.mkdtemp(prefix="srebot-test-")
os.environ.pop("SREBOT_BLACKLIST_PATH", None)
os.environ.pop("SREBOT_EXTERNAL_OUTBOX_PATH", None)
# No real game API backend: the tests install a fake one (tests/fakes_game.py).
os.environ["SREBOT_PRIVATE_DIR"] = ""
from WtFileUtils.Exceptions import VROMFSException  # noqa: E402

import bot.config  # noqa: E402,F401  (pins the storage root before any test module sets its own)
from bot.gamedata import GAMEDATA_DIR  # noqa: E402

# Some tests classify real vehicles and need the game files (see gamedata/README.md).
# Without them those tests are skipped, not failed.
GAME_FILES_PRESENT = (GAMEDATA_DIR / "char.vromfs.bin").is_file()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    try:
        return (yield)
    except VROMFSException:
        if GAME_FILES_PRESENT:
            raise
        pytest.skip(f"needs the game files in {GAMEDATA_DIR} (SREBOT_GAMEDATA_DIR)")


def pytest_pyfunc_call(pyfuncitem):
    if inspect.iscoroutinefunction(pyfuncitem.obj):
        args = {name: pyfuncitem.funcargs[name] for name in pyfuncitem._fixtureinfo.argnames}
        asyncio.run(pyfuncitem.obj(**args))
        return True
    return None
