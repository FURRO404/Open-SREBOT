"""Fetch the War Thunder game files the bot and website read.

- the vromfs archives (char, lang) and
  FONTS/symbols_skyquake.ttf, copied from a local War Thunder install
  (--wt-dir or WAR_THUNDER_DIR; else the Steam libraries are searched);
- ICONS/VEHICLES/*.png and ICONS/MINIS/*.png, downloaded from the
  War-Thunder-Datamine repository on GitHub (MINIS needs rsvg-convert).

Usage: python scripts/update_game_files.py [OUT_DIR] [--wt-dir DIR] [--skip-icons]

OUT_DIR defaults to $SREBOT_GAMEDATA_DIR, else gamedata/ in the repo.
With --schedule, data/SCHEDULE.txt (pasted season tiers) is also parsed into
data/SCHEDULE.json.
"""

# Standard Library Imports
import argparse
import asyncio
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

# Third-Party Library Imports
import aiohttp
from aiofiles import open as aioopen

# Local Imports
from WtFileUtils.vromfs.VROMFs import VROMFs

REPO_DIR = Path(__file__).resolve().parents[1]

GITHUB_API_BASE = "https://api.github.com/repos/gszabi99/War-Thunder-Datamine"
GITHUB_REF_URL = f"{GITHUB_API_BASE}/git/ref/heads/master"
TARGET_PATH = "atlases.vromfs.bin_u/units/"
GAMEUISKIN_PATH = "atlases.vromfs.bin_u/gameuiskin/"
GITHUB_COMMIT_URL = f"{GITHUB_API_BASE}/git/commits/"
# Files are read at the pinned commit, not at master. The datamine force-pushes master.
RAW_BASE_URL = "https://raw.githubusercontent.com/gszabi99/War-Thunder-Datamine/"
MAX_CONCURRENT = 50  # adjust if you hit rate limits
GITHUB_TREE_RETRIES = 7  # backoff spans ~2 min, enough to ride out a transient API outage
GITHUB_TREE_RETRY_STATUSES = {429, 500, 502, 503, 504}
GITHUB_MAX_RETRY_DELAY = 60


def _steam_roots() -> list[Path]:
    """Return the Steam root directories to search, most likely first.

    A Flatpak Steam keeps its whole home under ``~/.var/app/com.valvesoftware.Steam``,
    so none of the native paths exist on such a machine. Search both layouts.

    Returns:
        List of candidate Steam root paths. The paths can be absent.
    """
    if platform.system() == "Windows":
        return [Path("C:/Program Files (x86)/Steam"), Path("C:/Program Files/Steam")]
    home = Path.home()
    flatpak_home = home / ".var" / "app" / "com.valvesoftware.Steam"
    snap_home = home / "snap" / "steam" / "common"
    return [
        home / ".local" / "share" / "Steam",
        home / ".steam" / "steam",
        home / ".steam" / "root",
        flatpak_home / ".local" / "share" / "Steam",
        flatpak_home / ".steam" / "steam",
        snap_home / ".local" / "share" / "Steam",
        snap_home / ".steam" / "steam",
    ]


def _steam_libraries() -> list[Path]:
    """Return every Steam library directory on this machine.

    Steam records secondary libraries, which can be on other drives, in
    ``steamapps/libraryfolders.vdf``. Read that file so a move of the game to
    another drive does not need a code change.

    Returns:
        List of library paths, each the parent of a ``steamapps`` directory.
    """
    libraries: list[Path] = []
    path_re = re.compile(r'"path"\s*"([^"]+)"')

    for root in _steam_roots():
        if root in libraries:
            continue
        if (root / "steamapps").is_dir():
            libraries.append(root)

        vdf = root / "steamapps" / "libraryfolders.vdf"
        if not vdf.is_file():
            continue
        try:
            text = vdf.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in path_re.finditer(text):
            library = Path(match.group(1).replace("\\\\", "\\"))
            if library not in libraries:
                libraries.append(library)

    return libraries


def _default_wt_dir() -> Path:
    """Find the War Thunder installation directory.

    Searches every Steam library on this machine. If no library has the game,
    returns the first candidate path so the caller can report a clear error.

    Returns:
        Path to the War Thunder Steam installation directory.
    """
    candidates = [lib / "steamapps" / "common" / "War Thunder" for lib in _steam_libraries()]
    for candidate in candidates:
        if (candidate / "aces.vromfs.bin").is_file():
            return candidate
    if candidates:
        return candidates[0]
    return _steam_roots()[0] / "steamapps" / "common" / "War Thunder"


WAR_THUNDER_DIR = Path(os.environ.get("WAR_THUNDER_DIR", str(_default_wt_dir())))
VROMFS_FILES = [
    "char.vromfs.bin",  # vehicle classes
    "lang.vromfs.bin",  # vehicle and weapon names
]
REPO_DATA_DIR = REPO_DIR / "data"
# Fonts taken out of ui/fonts.vromfs.bin. The datamine does not carry this archive.
FONT_FILES = ["symbols_skyquake.ttf"]


def _set_out_dir(out_dir: Path) -> None:
    """Point every output path at *out_dir*."""
    global PROJECT_DIR, LOCAL_FONTS_DIR, LOCAL_ICONS_DIR, LOCAL_MINIS_DIR, LOCAL_MINIS_SVG_DIR
    PROJECT_DIR = out_dir
    LOCAL_FONTS_DIR = out_dir / "FONTS"
    LOCAL_ICONS_DIR = out_dir / "ICONS" / "VEHICLES"
    LOCAL_MINIS_DIR = out_dir / "ICONS" / "MINIS"
    LOCAL_MINIS_SVG_DIR = LOCAL_MINIS_DIR / "SVGs"


_set_out_dir(Path(os.environ.get("SREBOT_GAMEDATA_DIR", "").strip() or REPO_DIR / "gamedata"))

HEADERS = {"User-Agent": "IconUpdater/2.0"}

# Every step that fails adds a line here. The script exits with code 1 if it is not empty.
FAILURES: list[str] = []

_VERSION_RE = re.compile(r"\d+\.\d+\.\d+\.\d+")
# warthunder.yup is bencoded: the key "version" is followed by "<length>:<version>".
_YUP_VERSION_RE = re.compile(rb"7:version(\d+):")


def _parse_version(text: str) -> tuple[int, ...] | None:
    match = _VERSION_RE.search(text)
    return tuple(int(part) for part in match.group(0).split(".")) if match else None


def _format_version(version: tuple[int, ...] | None) -> str:
    return ".".join(map(str, version)) if version else "unknown"


def installed_version() -> tuple[int, ...] | None:
    """Read the game version from ``warthunder.yup``, which the game rewrites on each update.

    Returns:
        The four-part version, or None if the file is missing or has no version.
    """
    try:
        data = (WAR_THUNDER_DIR / "warthunder.yup").read_bytes()
    except OSError:
        return None
    match = _YUP_VERSION_RE.search(data)
    if not match:
        return None
    text = data[match.end():match.end() + int(match.group(1))]
    return _parse_version(text.decode("ascii", "replace"))


def check_versions(install: tuple[int, ...] | None, datamine: tuple[int, ...] | None) -> None:
    """Stop the run when the install and the datamine are on different game updates.

    The vromfs files come from the install and the icons come from the datamine. If the two
    are on different updates, new vehicles get icons but no names. A difference in the last
    (build) part only is a hotfix, so it gives a warning and the run continues.

    Raises:
        SystemExit: If the first three parts of the two versions differ.
    """
    print(f"Install version {_format_version(install)}, datamine version {_format_version(datamine)}")
    if install is None or datamine is None:
        print("⚠️ Cannot compare the versions; continuing without the check.")
        return
    if install[:3] != datamine[:3]:
        raise SystemExit(
            f"❌ The install ({_format_version(install)}) and the datamine ({_format_version(datamine)}) "
            "are on different game updates. Update the game, or wait for the datamine, then run again."
        )
    if install != datamine:
        print("⚠️ The build numbers differ; continuing.")

def _binary_cache_version(path: Path) -> tuple[int, ...]:
    """Sort key for a ``cache/binary.<version>/`` path.

    A plain string sort puts ``binary.2.9.0`` after ``binary.2.57.1``, so compare the
    version as numbers instead.

    Args:
        path: Path to a file inside a ``cache/binary.<version>/`` directory.

    Returns:
        Tuple of the version numbers, empty if the directory name has no version.
    """
    name = path.parent.name.removeprefix("binary.")
    parts = []
    for part in name.split("."):
        if not part.isdigit():
            return ()
        parts.append(int(part))
    return tuple(parts)


def _find_vromfs(filename: str) -> Path | None:
    """Locate a vromfs in the War Thunder install.

    Most sit directly in the install root, but some - the ``regional`` archives among
    them - are only ever written to the version-stamped ``cache/binary.<version>/``
    directory. The newest of those wins, since the cache keeps older builds around
    after a patch.

    Args:
        filename: Bare vromfs filename, e.g. ``"lang.vromfs.bin"``.

    Returns:
        Path to the file, or None if it is nowhere in the install.
    """
    root = WAR_THUNDER_DIR / filename
    if root.exists():
        return root

    cached = sorted(WAR_THUNDER_DIR.glob(f"cache/binary.*/{filename}"), key=_binary_cache_version)
    return cached[-1] if cached else None


def update_vromfs(install: tuple[int, ...] | None):
    """Copy .vromfs.bin files from the local War Thunder installation into the project directory.

    Args:
        install: The installed game version, used to refuse a cached file from an older update.
    """
    print("Updating vromfs files from War Thunder installation...")
    for filename in VROMFS_FILES:
        src = _find_vromfs(filename)
        dst = PROJECT_DIR / filename
        if src is None:
            FAILURES.append(f"{filename} not found under {WAR_THUNDER_DIR}")
            print(f"⚠️ {filename} not found under {WAR_THUNDER_DIR}")
            continue
        # The game writes the cache/binary.<version>/ files only after login, so after
        # an update the newest cache directory can still be from the previous update.
        cached = _binary_cache_version(src) if src.parent.name.startswith("binary.") else None
        if cached and install and cached != install[:len(cached)]:
            FAILURES.append(
                f"{filename} is from {src.parent.name}, but the game is {_format_version(install)}. "
                "Start the game and log in once so it writes the new cache, then run again."
            )
            print(f"⚠️ {filename} is from {src.parent.name}; not copied")
            continue
        shutil.copy2(src, dst)
        print(f"✅ Copied {filename}")

def update_fonts():
    """Copy the game's fonts out of ui/fonts.vromfs.bin into FONTS/."""
    print("Updating fonts from War Thunder installation...")
    LOCAL_FONTS_DIR.mkdir(parents=True, exist_ok=True)
    archive = WAR_THUNDER_DIR / "ui" / "fonts.vromfs.bin"
    if not archive.is_file():
        FAILURES.append(f"{archive} not found")
        print(f"⚠️ {archive} not found")
        return
    ttfs = VROMFs(str(archive)).get_directory()["ttfs"]
    for filename in FONT_FILES:
        font = ttfs[filename, 1] if ttfs is not None else None
        if font is None:
            FAILURES.append(f"{filename} not found in {archive.name}")
            print(f"⚠️ {filename} not found in {archive.name}")
            continue
        data = bytes(font.get_data())
        dst = LOCAL_FONTS_DIR / filename
        if dst.is_file() and dst.read_bytes() == data:
            print(f"✅ {filename} unchanged")
            continue
        dst.write_bytes(data)
        print(f"✅ Updated {filename}")

async def github_get_json(session, url, description):
    """GET a GitHub API endpoint as JSON, retrying transient failures with backoff.

    Args:
        session: An aiohttp.ClientSession for making HTTP requests.
        url: Fully-qualified GitHub API URL to fetch.
        description: Human-readable label for the request, used in log messages.

    Returns:
        Decoded JSON payload from the GitHub API.

    Raises:
        RuntimeError: If the request never succeeds within GITHUB_TREE_RETRIES attempts.
    """
    for attempt in range(1, GITHUB_TREE_RETRIES + 1):
        try:
            async with session.get(url, headers=HEADERS) as resp:
                if resp.status == 200:
                    return await resp.json()

                text = await resp.text()
                if resp.status in GITHUB_TREE_RETRY_STATUSES and attempt < GITHUB_TREE_RETRIES:
                    retry_after = resp.headers.get("Retry-After")
                    if retry_after and retry_after.isdigit():
                        delay = int(retry_after)
                    else:
                        delay = min(2 ** attempt, GITHUB_MAX_RETRY_DELAY)
                    print(f"⚠️ GitHub API error {resp.status} for {description}; retrying in {delay}s ({attempt}/{GITHUB_TREE_RETRIES})...")
                    await asyncio.sleep(delay)
                    continue

                raise RuntimeError(f"GitHub API error {resp.status} for {description}: {text[:200]}")
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            if attempt >= GITHUB_TREE_RETRIES:
                raise RuntimeError(f"GitHub API request for {description} failed after {GITHUB_TREE_RETRIES} attempts: {e}") from e
            delay = min(2 ** attempt, GITHUB_MAX_RETRY_DELAY)
            print(f"⚠️ GitHub API request for {description} failed: {e}; retrying in {delay}s ({attempt}/{GITHUB_TREE_RETRIES})...")
            await asyncio.sleep(delay)

    raise RuntimeError(f"GitHub API request for {description} failed unexpectedly")


async def fetch_head_commit(session):
    """Resolve the current master HEAD commit SHA.

    Pinning both subtree fetches to one commit keeps them consistent even if the
    repo is pushed to mid-run.

    Args:
        session: An aiohttp.ClientSession for making HTTP requests.

    Returns:
        Commit SHA string for the tip of master.
    """
    ref_data = await github_get_json(session, GITHUB_REF_URL, "master ref")
    return ref_data["object"]["sha"]


async def fetch_datamine_version(session, commit_sha):
    """Read the game version from the commit message. The datamine names each commit after it.

    Args:
        session: An aiohttp.ClientSession for making HTTP requests.
        commit_sha: Commit SHA to read.

    Returns:
        The four-part version, or None if the message has no version.
    """
    commit = await github_get_json(session, GITHUB_COMMIT_URL + commit_sha, "commit")
    return _parse_version(commit.get("message", ""))


async def fetch_subtree(session, commit_sha, target_path):
    """Fetch the tree for a single directory instead of the whole repo.

    The full recursive tree for this repo is ~16 MB / 57k entries, which is both
    slow and prone to transient 500s. Each directory we actually need is a small
    fraction of that.

    Args:
        session: An aiohttp.ClientSession for making HTTP requests.
        commit_sha: Commit SHA to read the directory from.
        target_path: Repo-relative directory path, with a trailing slash.

    Returns:
        Git tree payload whose entry paths are relative to target_path.
    """
    tree_ish = quote(f"{commit_sha}:{target_path.rstrip('/')}", safe="")
    url = f"{GITHUB_API_BASE}/git/trees/{tree_ish}?recursive=1"
    return await github_get_json(session, url, target_path)


def build_file_list(data, commit_sha, target_path, name_filter=None):
    """Build downloadable file metadata from a subtree payload.

    Args:
        data: Git tree payload from fetch_subtree, with paths relative to target_path.
        commit_sha: Commit SHA the tree was read from. The download URLs use it too.
        target_path: Repo-relative directory the subtree was fetched from, with a trailing slash.
        name_filter: Optional predicate on the file's base name.

    Returns:
        List of dicts with 'name' and 'download_url' keys.
    """
    files = []
    for item in data.get("tree", []):
        if item["type"] == "blob":
            name = item["path"].split("/")[-1]
            if name_filter and not name_filter(name):
                continue
            files.append({
                "name": name,
                "download_url": f"{RAW_BASE_URL}{commit_sha}/{target_path}{item['path']}"
            })
    return files


async def fetch_file_list(session, commit_sha):
    """Fetch the list of unit icon files from the War Thunder Datamine GitHub repo.

    Args:
        session: An aiohttp.ClientSession for making HTTP requests.
        commit_sha: Commit SHA to read the directory from.

    Returns:
        List of dicts with 'name' and 'download_url' keys for each icon file.
    """
    tree_data = await fetch_subtree(session, commit_sha, TARGET_PATH)
    return build_file_list(tree_data, commit_sha, TARGET_PATH)


async def fetch_gameuiskin_list(session, commit_sha):
    """Fetch the list of *_ico.svg files from the gameuiskin atlas directory.

    Args:
        session: An aiohttp.ClientSession for making HTTP requests.
        commit_sha: Commit SHA to read the directory from.

    Returns:
        List of dicts with 'name' and 'download_url' keys for each _ico.svg file.
    """
    tree_data = await fetch_subtree(session, commit_sha, GAMEUISKIN_PATH)
    return build_file_list(tree_data, commit_sha, GAMEUISKIN_PATH, lambda name: name.endswith("_ico.svg"))

async def download_file(session, item, sem, stats):
    """Download a single icon file if it is new or has changed.

    Args:
        session: An aiohttp.ClientSession.
        item: Dict with 'name' and 'download_url' keys.
        sem: asyncio.Semaphore for concurrency limiting.
        stats: Mutable dict tracking 'new', 'updated', and 'skipped' counts.
    """
    async with sem:
        name = item["name"]
        url = item["download_url"]
        local_path = LOCAL_ICONS_DIR / name

        try:
            async with session.get(url) as resp:
                if resp.status != 200:
                    FAILURES.append(f"download {name}: HTTP {resp.status}")
                    print(f"Failed {name}: {resp.status}")
                    return

                data = await resp.read()

                # Check if file already exists with identical content
                if local_path.exists():
                    existing = local_path.read_bytes()
                    if existing == data:
                        stats["skipped"] += 1
                        return
                    print(f"Updated: {name}")
                    stats["updated"] += 1
                else:
                    print(f"New: {name}")
                    stats["new"] += 1

                async with aioopen(local_path, "wb") as f:
                    await f.write(data)
        except Exception as e:
            FAILURES.append(f"download {name}: {e}")
            print(f"⚠️ Error downloading {name}: {e}")

async def download_mini(session, item, sem):
    """Download a single mini icon SVG unconditionally (temporary file for PNG conversion).

    Args:
        session: An aiohttp.ClientSession.
        item: Dict with 'name' and 'download_url' keys.
        sem: asyncio.Semaphore for concurrency limiting.
    """
    async with sem:
        name = item["name"]
        url = item["download_url"]
        local_path = LOCAL_MINIS_SVG_DIR / name

        try:
            async with session.get(url) as resp:
                if resp.status != 200:
                    FAILURES.append(f"download {name}: HTTP {resp.status}")
                    print(f"Failed {name}: {resp.status}")
                    return

                async with aioopen(local_path, "wb") as f:
                    await f.write(await resp.read())
        except Exception as e:
            FAILURES.append(f"download {name}: {e}")
            print(f"⚠️ Error downloading {name}: {e}")


def convert_svgs_to_pngs(svg_dir: Path, out_dir: Path, height: int = 128):
    """Batch convert all SVG files in *svg_dir* to PNG in *out_dir* using rsvg-convert.

    Only the height is fixed; width scales to preserve aspect ratio.
    Reports new PNGs, updated PNGs, and unchanged PNGs.
    Requires ``rsvg-convert`` to be installed (librsvg2-bin).

    Args:
        svg_dir: Path to the directory containing SVG files.
        out_dir: Path to write the output PNG files.
        height: Height in pixels for the rasterised PNGs (width scales proportionally).
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    svgs = list(svg_dir.glob("*.svg"))
    if not svgs:
        print("No SVGs to convert.")
        return

    new = 0
    updated = 0
    skipped = 0
    for svg_path in svgs:
        png_path = out_dir / svg_path.with_suffix(".png").name
        old_bytes = png_path.read_bytes() if png_path.exists() else None

        try:
            subprocess.run(
                ["rsvg-convert", "-h", str(height), str(svg_path), "-o", str(png_path)],
                check=True, capture_output=True,
            )
            new_bytes = png_path.read_bytes()
            if old_bytes is None:
                print(f"New: {png_path.name}")
                new += 1
            elif old_bytes != new_bytes:
                print(f"Updated: {png_path.name}")
                updated += 1
            else:
                skipped += 1
        except FileNotFoundError:
            FAILURES.append("rsvg-convert not found")
            print("⚠️ rsvg-convert not found! Install librsvg2-bin (apt) or librsvg2-tools.")
            return
        except subprocess.CalledProcessError as e:
            FAILURES.append(f"convert {svg_path.name}")
            print(f"⚠️ Failed to convert {svg_path.name}: {e.stderr.decode()[:100]}")

    print(f"\n🎯 Mini icon update complete. {new} new, {updated} updated, {skipped} unchanged.")


async def main(skip_icons: bool = False):
    """Run the full update pipeline: check versions, copy vromfs, then download all changed icons."""
    PROJECT_DIR.mkdir(parents=True, exist_ok=True)
    if skip_icons:
        # No datamine, so there is nothing to compare the install with.
        update_vromfs(installed_version())
        update_fonts()
        return
    LOCAL_ICONS_DIR.mkdir(parents=True, exist_ok=True)
    sem = asyncio.Semaphore(MAX_CONCURRENT)

    stats = {"new": 0, "updated": 0, "skipped": 0}

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=600)) as session:
        print("Resolving GitHub master HEAD...")
        commit_sha = await fetch_head_commit(session)
        print(f"Using commit {commit_sha[:10]}")

        install = installed_version()
        check_versions(install, await fetch_datamine_version(session, commit_sha))
        update_vromfs(install)
        update_fonts()
        print()

        # --- Vehicle atlas icons (VEHICLES/) ---
        print("Building icon list...")
        files = await fetch_file_list(session, commit_sha)
        print(f"Found {len(files)} files, checking for changes...")

        tasks = [download_file(session, item, sem, stats) for item in files]
        await asyncio.gather(*tasks)

        print(f"\n🎯 Icon update complete. {stats['new']} new, {stats['updated']} updated, {stats['skipped']} unchanged.")

        # --- Mini vehicle silhouette icons (MINIS/SVGs/ -> MINIS/*.png) ---
        LOCAL_MINIS_SVG_DIR.mkdir(parents=True, exist_ok=True)
        print("\nBuilding mini icon (gameuiskin) list...")
        mini_files = await fetch_gameuiskin_list(session, commit_sha)
        print(f"Found {len(mini_files)} _ico.svg files, downloading...")

        mini_tasks = [download_mini(session, item, sem) for item in mini_files]
        await asyncio.gather(*mini_tasks)

    # Convert SVGs to PNGs, report new/updated/unchanged, then clean up SVGs
    print("\nConverting mini icon SVGs to PNGs...")
    convert_svgs_to_pngs(LOCAL_MINIS_SVG_DIR, LOCAL_MINIS_DIR, height=128)
    shutil.rmtree(LOCAL_MINIS_SVG_DIR, ignore_errors=True)

def parse_schedule_text(text, year=None, hour_offset=0):
    """
    Parse a season schedule from pasted text into a JSON-ready list.

    Handles lines like:
        1 week мах BR 14.3 (01.01 — 07.01)
        Until the end of season, мах BR 5.0 (24.02 — 28.02)

    Each entry contains:
        max_br        – float, maximum battle rating for the period
        start         – int, Unix timestamp at midnight UTC of the start date
        end           – int, Unix timestamp when the next BR window starts
        start_discord – Discord timestamp string <t:...:D>
        end_discord   – Discord timestamp string <t:...:D>

    Args:
        text:        raw schedule text (multi-line)
        year:        4-digit int year (defaults to current UTC year)
        hour_offset: hours to shift every timestamp (e.g. -17 subtracts 17 hours)
    """

    if year is None:
        year = datetime.now(tz=timezone.utc).year

    br_re   = re.compile(r'BR\s+([\d.]+)')
    date_re = re.compile(r'\((\d{2})\.(\d{2})\s*[—–\-]+\s*(\d{2})\.(\d{2})\)')
    shift   = hour_offset * 3600

    results = []
    for line in text.strip().splitlines():
        line = line.strip()
        if not line:
            continue

        br_match   = br_re.search(line)
        date_match = date_re.search(line)
        if not br_match or not date_match:
            continue

        max_br = float(br_match.group(1))
        s_day, s_mon, e_day, e_mon = (int(x) for x in date_match.groups())

        start_dt = datetime(year, s_mon, s_day, 0, 0, 0, tzinfo=timezone.utc)
        end_dt   = datetime(year, e_mon, e_day, 0, 0, 0, tzinfo=timezone.utc)
        start_ts = int(start_dt.timestamp()) + shift
        # The last tier runs to 23:59:59 UTC on its end date, the season end in constants/seasons.
        end_ts   = int(end_dt.timestamp()) + 24 * 3600 - 1

        results.append({
            "max_br":        max_br,
            "start":         start_ts,
            "end":           end_ts,
            "start_discord": f"<t:{start_ts}:D>",
            "end_discord":   f"<t:{end_ts}:D>",
        })

    for i, entry in enumerate(results):
        if i + 1 < len(results):
            entry["end"] = results[i + 1]["start"]
        entry["end_discord"] = f"<t:{entry['end']}:D>"

    return results


_SCHEDULE_TXT  = REPO_DATA_DIR / "SCHEDULE.txt"
_SCHEDULE_JSON = REPO_DATA_DIR / "SCHEDULE.json"
_SCHEDULE_HOUR_OFFSET = 8  # tiers start at 08:00 UTC since 2026-V


def update_schedule():
    """Parse SCHEDULE.txt and write the resulting JSON schedule to SCHEDULE.json."""
    if not _SCHEDULE_TXT.exists():
        print(f"⚠️  {_SCHEDULE_TXT} not found, skipping schedule update.")
        return
    text = _SCHEDULE_TXT.read_text(encoding="utf-8")
    data = parse_schedule_text(text, hour_offset=_SCHEDULE_HOUR_OFFSET)
    _SCHEDULE_JSON.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print(f"✅ Schedule updated — {len(data)} entries written to {_SCHEDULE_JSON.name}")


def _parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Fetch the War Thunder game files into a game data directory.")
    ap.add_argument("out_dir", nargs="?", type=Path, help="default: $SREBOT_GAMEDATA_DIR, else gamedata/")
    ap.add_argument("--wt-dir", type=Path, help="War Thunder install (default: $WAR_THUNDER_DIR or Steam)")
    ap.add_argument("--skip-icons", action="store_true", help="copy the vromfs files and fonts only")
    ap.add_argument("--schedule", action="store_true", help="also parse data/SCHEDULE.txt into SCHEDULE.json")
    return ap.parse_args()


if __name__ == "__main__":
    args = _parse_args()
    if args.out_dir:
        _set_out_dir(args.out_dir.resolve())
    if args.wt_dir:
        WAR_THUNDER_DIR = args.wt_dir.resolve()
    print(f"Game data directory: {PROJECT_DIR}")
    if args.schedule:
        update_schedule()
    asyncio.run(main(args.skip_icons))
    if FAILURES:
        print(f"\n❌ {len(FAILURES)} step(s) failed:")
        for failure in FAILURES:
            print(f"  - {failure}")
        sys.exit(1)
