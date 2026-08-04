"""Runtime data locations for the local ledger application.

User bills and generated reports must live outside the source checkout by
default.  ``WX_LEDGER_DATA_DIR`` is intentionally the single override so a
portable or test deployment can choose an explicit, isolated location.
"""

from __future__ import annotations

import os
from pathlib import Path


APP_DATA_DIR_NAME = "WxLedger"


def get_data_dir() -> Path:
    """Return the application data directory, resolving the environment override."""
    configured = os.environ.get("WX_LEDGER_DATA_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()

    if os.name == "nt":
        root = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        base = Path(root).expanduser() if root else Path.home() / "AppData" / "Local"
    else:
        root = os.environ.get("XDG_DATA_HOME", "").strip()
        base = Path(root).expanduser() if root else Path.home() / ".local" / "share"
    return (base / APP_DATA_DIR_NAME).resolve()


def get_db_path() -> Path:
    return get_data_dir() / "wechat_ledger.db"


def get_import_dir() -> Path:
    return get_data_dir() / "imports"


def get_output_dir() -> Path:
    return get_data_dir() / "output"


# These aliases make the default locations convenient for callers that need a
# stable value for CLI help or configuration display.  Runtime code uses the
# functions above so environment changes made before app initialization are
# still honored.
DEFAULT_DATA_DIR = get_data_dir()
DEFAULT_DB_PATH = get_db_path()
DEFAULT_IMPORT_DIR = get_import_dir()
DEFAULT_OUTPUT_DIR = get_output_dir()


__all__ = [
    "APP_DATA_DIR_NAME",
    "DEFAULT_DATA_DIR",
    "DEFAULT_DB_PATH",
    "DEFAULT_IMPORT_DIR",
    "DEFAULT_OUTPUT_DIR",
    "get_data_dir",
    "get_db_path",
    "get_import_dir",
    "get_output_dir",
]
