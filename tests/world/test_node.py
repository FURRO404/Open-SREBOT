"""The API and website test suites (node --test), run against the synthetic volume.

They skip when node or the node packages are not installed (`npm ci` in api/
and in web/).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
NODE = shutil.which("node")


def _run(args, cwd, volume, tmp_path, gamedata=False):
    copy = tmp_path / "volume"
    shutil.copytree(volume, copy)
    env = {
        **os.environ,
        "SREBOT_TEST_STORAGE": str(copy),
        "STORAGE_VOL_PATH": str(copy),
        "PYTHON_BIN": sys.executable,
        "SREBOT_API_BEARER_TOKEN": "",
        "TURNSTILE_SECRET_KEY": "",
        "SREBOT_TEST_GAMEDATA": "1" if gamedata else "",
    }
    result = subprocess.run([NODE, "--test", *args], cwd=cwd, env=env, capture_output=True, text=True,
                            timeout=600)
    assert result.returncode == 0, result.stdout[-6000:] + result.stderr[-3000:]
    return result.stdout


@pytest.mark.skipif(not NODE or not (ROOT / "api" / "node_modules" / "express").is_dir(),
                    reason="needs node and `npm ci` in api/")
def test_api_suite(storage, tmp_path):
    out = _run(["test/"], ROOT / "api", storage["root"], tmp_path)
    assert "skipped 0" in out and "fail 0" in out


@pytest.mark.skipif(not NODE or not (ROOT / "web" / "node_modules" / "express").is_dir()
                    or not (ROOT / "api" / "node_modules" / "express").is_dir(),
                    reason="needs node and `npm ci` in api/ and in web/")
def test_web_suite(storage, game_tables, tmp_path):
    out = _run(["test/"], ROOT / "web", storage["root"], tmp_path, gamedata=game_tables == "real")
    assert "skipped 0" in out and "fail 0" in out
