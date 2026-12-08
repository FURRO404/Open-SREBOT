"""War Thunder game data readers: vromfs tables (data_parser) and the
Spectra replay decoder (spectra_*, with the protobuf schemas in schemas/).

The game files themselves are not in the repo. `GAMEDATA_DIR` is where they
are read from at runtime: `$SREBOT_GAMEDATA_DIR` when set, else `gamedata/`
at the repo root. gamedata/README.md lists what must be there.
"""
import os
from pathlib import Path

GAMEDATA_DIR: Path = Path(
    os.environ.get("SREBOT_GAMEDATA_DIR", "").strip() or Path(__file__).resolve().parents[2] / "gamedata"
)

__all__ = ["GAMEDATA_DIR"]
