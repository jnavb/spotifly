"""Loads ../spotify_migrate.py as the engine: auth, API client, file formats.

The script is being worked on separately, so spotifly imports it instead of
copying it. Set SPOTIFLY_CORE to point at another copy.
"""

import importlib.util
import os
import sys
from pathlib import Path

_path = Path(os.environ.get("SPOTIFLY_CORE") or Path(__file__).resolve().parents[3] / "spotify_migrate.py")
if not _path.exists():
    sys.exit(f"spotifly: engine not found at {_path} (set SPOTIFLY_CORE)")
_spec = importlib.util.spec_from_file_location("spotify_migrate", _path)
core = importlib.util.module_from_spec(_spec)
sys.modules["spotify_migrate"] = core
_spec.loader.exec_module(core)

SPOTIFLY_DIR = core.CONFIG_DIR / "spotifly"
