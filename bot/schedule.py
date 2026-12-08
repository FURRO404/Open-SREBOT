"""Season schedule (data/seasons) and the SQB time slots and windows."""
import re
import time
from datetime import datetime, timedelta, timezone
from datetime import time as dt_time
from typing import Dict, List, Optional, TypedDict

from bot.config import DATA_DIR

# ---------------------------------------------------------------------------
# Season schedule parsed from data/seasons (shared with the API).
# ---------------------------------------------------------------------------

# ============================================================================
# SEASON SCHEDULE (same parser as api/shared/seasons.js)
# ============================================================================

SEASONS_FILE = DATA_DIR / "seasons"

_SEASON_HEADER_RE = re.compile(r"^\s*(\d{4})-(I{1,3}|IV|VI{0,3}|IX|X)\s*$")

_WEEK_LINE_RE = re.compile(
    r"^week\s+\d+\s+\(\d{2}\.\d{2}\s+[—-]\s+\d{2}\.\d{2}\)\s+<t:(\d+):R>"
)

_EOS_LINE_RE = re.compile(
    r"^until\s+eos\s+\(\d{2}\.\d{2}\s+[—-]\s+(\d{2})\.(\d{2})\)\s+<t:(\d+):R>"
)

class SeasonRange(TypedDict):
    start: int
    end: int
    status: str  # "in_progress" or "completed"

def _end_of_day_utc(year: int, day: int, month: int) -> int:
    return int(datetime(year, month, day, 23, 59, 59, tzinfo=timezone.utc).timestamp())

def _parse_seasons_file(content: str) -> Dict[str, Dict[str, int]]:
    """Parse into {name: {start, end}} without computed status."""
    out: Dict[str, Dict[str, int]] = {}
    current: Optional[str] = None
    first_ts: Optional[int] = None
    eos_day: Optional[int] = None
    eos_month: Optional[int] = None

    def commit() -> None:
        nonlocal current, first_ts, eos_day, eos_month
        if current and first_ts is not None and eos_day is not None and eos_month is not None:
            year = int(current.split("-")[0])
            out[current] = {
                "start": first_ts,
                "end": _end_of_day_utc(year, eos_day, eos_month),
            }
        current = None
        first_ts = None
        eos_day = None
        eos_month = None

    for line in content.split("\n"):
        h = _SEASON_HEADER_RE.match(line)
        if h:
            commit()
            current = f"{h.group(1)}-{h.group(2)}"
            continue
        if not current:
            continue
        w = _WEEK_LINE_RE.match(line)
        if w and first_ts is None:
            first_ts = int(w.group(1))
            continue
        e = _EOS_LINE_RE.match(line)
        if e:
            eos_day = int(e.group(1))
            eos_month = int(e.group(2))
    commit()
    return out

_seasons_cached_content: Optional[str] = None

_seasons_cached_parsed: Optional[Dict[str, Dict[str, int]]] = None

def _load_seasons() -> tuple[str, Dict[str, Dict[str, int]]]:
    global _seasons_cached_content, _seasons_cached_parsed
    if _seasons_cached_content is None or _seasons_cached_parsed is None:
        _seasons_cached_content = SEASONS_FILE.read_text(encoding="utf-8")
        _seasons_cached_parsed = _parse_seasons_file(_seasons_cached_content)
    return _seasons_cached_content, _seasons_cached_parsed

def get_seasons() -> Dict[str, SeasonRange]:
    """Return all seasons with computed status based on current time."""
    _, parsed = _load_seasons()
    now = int(time.time())
    out: Dict[str, SeasonRange] = {}
    for name, rng in parsed.items():
        out[name] = {
            "start": rng["start"],
            "end": rng["end"],
            "status": "completed" if rng["end"] < now else "in_progress",
        }
    return out

def get_season_range(name: str) -> Optional[SeasonRange]:
    return get_seasons().get(name)

def get_week_boundaries(name: str) -> List[int]:
    """All `week N (…) <t:TS:R>` timestamps for the given season, in order."""
    content, _ = _load_seasons()
    out: List[int] = []
    in_season = False
    week_ts = re.compile(r"<t:(\d+):R>")
    for line in content.split("\n"):
        h = _SEASON_HEADER_RE.match(line)
        if h:
            in_season = f"{h.group(1)}-{h.group(2)}" == name
            continue
        if not in_season:
            continue
        m = week_ts.search(line)
        if m:
            out.append(int(m.group(1)))
    return out


# ---------------------------------------------------------------------------
# Squadron battle time slots (UTC) and the windows derived from them.
# ---------------------------------------------------------------------------

# ── SQB schedule (UTC, DST-immune) ───────────────────────────────────────────
# Edit SQB_SLOTS_POSTED and the margin constants when Gaijin changes the
# season schedule; every downstream time derives from these.
SQB_SLOTS_POSTED: List[tuple[str, dt_time, dt_time]] = [
    ("EU", dt_time(14, 0), dt_time(22, 0)),
    ("NA", dt_time(1, 0),  dt_time(7, 0)),
]

# Hourly squadron-points snapshot window (consumed by squadron_stats_tracker_task in tasks.py)
SQB_STATS_TRACKER_PRE_MIN:   int = 5    # snapshot window opens this many minutes before posted start

SQB_STATS_TRACKER_POST_MIN:  int = 10   # snapshot window closes this many minutes after posted end

# Per-minute boundary snapshot ticks (consumed by squadron_stats_boundary_task in tasks.py)
SQB_BOUNDARY_PRE_MIN:        int = 10   # boundary tick this many minutes before posted start

SQB_BOUNDARY_POST_MIN:       int = 30   # boundary tick this many minutes after posted end

def _shift_time(t: dt_time, minutes: int) -> dt_time:
    total = (t.hour * 60 + t.minute + minutes) % (24 * 60)
    return dt_time(total // 60, total % 60)

SQB_STATS_TRACKER_WINDOWS: List[tuple[str, dt_time, dt_time]] = [
    (name, _shift_time(s, -SQB_STATS_TRACKER_PRE_MIN), _shift_time(e, SQB_STATS_TRACKER_POST_MIN))
    for name, s, e in SQB_SLOTS_POSTED
]

SQB_BOUNDARY_TIMES: List[dt_time] = [
    edge
    for _, posted_start, posted_end in SQB_SLOTS_POSTED
    for edge in (
        _shift_time(posted_start, -SQB_BOUNDARY_PRE_MIN),
        _shift_time(posted_end,    SQB_BOUNDARY_POST_MIN),
    )
]

# ============================================================================
# TIME UTILITIES
# ============================================================================

def get_most_recent_posted_timeslot_window(
    region: str, now: Optional[datetime] = None, end_grace_minutes: int = 0
) -> Optional[tuple[int, int]]:
    """Return the most recently completed posted SQB slot for a region.

    The returned window is based on `SQB_SLOTS_POSTED`, with an optional end
    grace applied only to the slot end. Result is `(start_ts, end_ts)` in UTC
    epoch seconds. If the current day's slot has not ended yet, fall back to
    the previous day's occurrence for that region.
    """
    now_utc = now.astimezone(timezone.utc) if now else datetime.now(timezone.utc)
    target = str(region or "").upper()

    for slot_region, posted_start, posted_end in SQB_SLOTS_POSTED:
        if slot_region.upper() != target:
            continue

        start_dt = now_utc.replace(
            hour=posted_start.hour,
            minute=posted_start.minute,
            second=0,
            microsecond=0,
        )
        end_dt = now_utc.replace(
            hour=posted_end.hour,
            minute=posted_end.minute,
            second=0,
            microsecond=0,
        )

        if end_dt <= start_dt:
            end_dt += timedelta(days=1)
        if end_grace_minutes:
            end_dt += timedelta(minutes=end_grace_minutes)
        if now_utc < end_dt:
            start_dt -= timedelta(days=1)
            end_dt -= timedelta(days=1)

        return int(start_dt.timestamp()), int(end_dt.timestamp())

    return None
