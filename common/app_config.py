"""Where Jarvis keeps its data, and the settings it starts with.

Settings are read in this order (first one wins):
  1. real environment variables
  2. <data dir>/.env, then ./.env  - optional overrides for power users and development
  3. jarvis_config.json shipped with the app - the product defaults: the Microsoft app (client) ID and the Jarvis
     Gateway URL. These are not secrets; the installer ships them so users have nothing to set up.

Data directory: JARVIS_DATA_DIR if set; %LOCALAPPDATA%\\Jarvis for the installed app; ./data when running from source.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

APP_ROOT = Path(__file__).resolve().parent.parent          # source tree, or the unpacked bundle when frozen
FROZEN = bool(getattr(sys, "frozen", False))
_loaded = False


def data_dir() -> Path:
    raw = os.environ.get("JARVIS_DATA_DIR")
    if raw:
        path = Path(raw)
    elif FROZEN:
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        path = Path(base) / "Jarvis"
    else:
        path = APP_ROOT / "data"
    path.mkdir(parents=True, exist_ok=True)
    return path


def bundled_config() -> dict:
    for candidate in (APP_ROOT / "jarvis_config.json", Path(sys.executable).parent / "jarvis_config.json"):
        if candidate.is_file():
            try:
                return json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                pass
    return {}


def load() -> None:
    """Apply settings once at startup (before other modules read os.environ)."""
    global _loaded
    if _loaded:
        return
    _loaded = True
    load_dotenv(data_dir() / ".env")
    if not FROZEN:
        load_dotenv()                                        # ./.env when running from source
    for key, value in bundled_config().items():
        if isinstance(value, (str, int, float, bool)) and not key.startswith("_"):
            os.environ.setdefault(key, str(value).lower() if isinstance(value, bool) else str(value))
    if FROZEN:
        os.environ.setdefault("JARVIS_DB_PATH", str(data_dir() / "jarvis.db"))
