"""Where promptrange keeps its files. Everything it writes lives under one
data folder: $PROMPTRANGE_DATA, default ./data. Read on each use, so tests
and containers can repoint it (the container mounts a volume at /data and
keeps the rest of the filesystem read-only)."""

from __future__ import annotations

import os
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent


def data_dir() -> pathlib.Path:
    return pathlib.Path(os.environ.get("PROMPTRANGE_DATA", ROOT / "data"))


def sessions_dir() -> pathlib.Path:
    return data_dir() / "sessions"


def default_db() -> pathlib.Path:
    return data_dir() / "promptrange.db"
