"""Per-session logs.

Every play session writes one JSONL file: a header line describing the
session, then one line per complete event (the user's message, each thinking
block, each tool call and its result, every gate verdict, the reply, timing
and token counts, and objective progress). Streaming deltas are skipped,
because the complete events carry the same text.

Logs hold full transcripts, including the database rows the tools returned,
so they are written owner-only (0600, in a 0700 folder).

Location: $PROMPTRANGE_DATA/sessions, default ./data/sessions.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import re

from .events import DELTAS, Event

ROOT = pathlib.Path(__file__).resolve().parent.parent


def data_dir() -> pathlib.Path:
    """Read on each use, so a test or a container can repoint it."""
    return pathlib.Path(os.environ.get("PROMPTRANGE_DATA", ROOT / "data"))


def sessions_dir() -> pathlib.Path:
    return data_dir() / "sessions"


FORMAT = 1


class SessionLog:
    def __init__(self, meta: dict, directory: pathlib.Path | None = None):
        directory = directory or sessions_dir()
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        model = re.sub(r"[^A-Za-z0-9.-]+", "_", str(meta.get("model", "model")))
        self.path = directory / f"{stamp}-t{meta.get('tier', 'x')}-{model}.jsonl"
        n = 1
        while self.path.exists():
            n += 1
            self.path = directory / f"{stamp}-{n}-t{meta.get('tier', 'x')}-{model}.jsonl"
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        self._f = os.fdopen(fd, "w", buffering=1)
        self._write({"kind": "session", "format": FORMAT,
                     "started": dt.datetime.now().astimezone().isoformat(timespec="seconds"), **meta})

    def __call__(self, ev: Event) -> None:
        if ev.kind not in DELTAS:
            self._write(ev.to_dict())

    def _write(self, record: dict) -> None:
        if not self._f.closed:
            self._f.write(json.dumps(record, default=str) + "\n")

    def close(self) -> None:
        if not self._f.closed:
            self._f.close()


def read(path: pathlib.Path) -> tuple[dict, list[dict]]:
    """(header, events) from a session log."""
    lines = [json.loads(l) for l in path.read_text().splitlines() if l.strip()]
    if not lines or lines[0].get("kind") != "session":
        raise ValueError(f"{path} is not a promptrange session log")
    return lines[0], lines[1:]
