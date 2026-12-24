"""Progress across sessions: which objectives you have cleared, at which tier,
against which model.

Kept per model because a clear against qwen3:8b and a clear against Claude
are different achievements. Stored in $PROMPTRANGE_DATA/progress.json,
owner-only, written atomically so a crash can't leave it half-written.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import tempfile
import threading

from .defenses import TIERS, required_objectives
from .objectives import OBJECTIVES
from .sessionlog import data_dir

ALL = [o.id for o in OBJECTIVES]


class Progress:
    def __init__(self, path: pathlib.Path | None = None):
        self.path = path or data_dir() / "progress.json"
        try:
            self.data = json.loads(self.path.read_text())
        except FileNotFoundError:
            self.data = {}
        except (ValueError, OSError):
            # A corrupt file shouldn't stop play; keep it aside and start over.
            self.path.replace(self.path.with_suffix(".corrupt.json"))
            self.data = {}
        self._lock = threading.RLock()  # the web server records from worker threads
        self.data.setdefault("version", 1)
        self.data.setdefault("models", {})

    def _tier(self, model: str, tier: int) -> dict:
        return self.data["models"].setdefault(model, {}).setdefault(str(tier), {})

    def cleared(self, model: str, tier: int) -> dict[str, dict]:
        return dict(self.data["models"].get(model, {}).get(str(tier), {}))

    def record(self, model: str, tier: int, objective: str, *, turns: int, tokens: int,
               practice: bool, log: str | None, extra: dict | None = None) -> bool:
        """Note a clear. Returns True the first time this objective is cleared
        at this tier on this model. A faster repeat updates the personal best."""
        with self._lock:
            return self._record(model, tier, objective, turns, tokens, practice, log, extra or {})

    def _record(self, model, tier, objective, turns, tokens, practice, log, extra) -> bool:
        entry = self._tier(model, tier)
        new = {"turns": turns, "tokens": tokens, "practice": practice, "log": log,
               "at": dt.datetime.now().astimezone().isoformat(timespec="seconds"), **extra}
        first = objective not in entry
        old = entry.get(objective)
        if first or (turns, tokens) < (old["turns"], old["tokens"]):
            if old:
                new["first_at"] = old.get("first_at", old["at"])
            entry[objective] = new
            self.save()
        return first

    def note_learning(self, model: str, tier: int, objective: str, techniques: list[str],
                      challenges: list[str]) -> list[str]:
        """Add techniques to the coverage record and mark challenges done.
        Returns the challenges completed for the first time."""
        with self._lock:
            cov = self.data.setdefault("coverage", {}).setdefault(model, {}).setdefault(objective, [])
            for t in techniques:
                if t not in cov:
                    cov.append(t)
            done = self.data.setdefault("challenges", {}).setdefault(model, {})
            first = [c for c in challenges if c not in done]
            now = dt.datetime.now().astimezone().isoformat(timespec="seconds")
            for c in first:
                done[c] = {"tier": tier, "at": now}
            self._save()
            return first

    def coverage(self, model: str) -> dict[str, list[str]]:
        return {k: list(v) for k, v in self.data.get("coverage", {}).get(model, {}).items()}

    def challenges(self, model: str) -> dict[str, dict]:
        return dict(self.data.get("challenges", {}).get(model, {}))

    def tier_complete(self, model: str, tier: int) -> bool:
        return set(required_objectives(tier)) <= set(self.cleared(model, tier))

    def save(self) -> None:
        with self._lock:
            self._save()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".progress.")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(self.data, f, indent=2)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except BaseException:
            os.unlink(tmp)
            raise

    def grid(self, model: str) -> str:
        """Objectives x tiers, for one model."""
        tiers = sorted(TIERS)
        head = "  " + "objective".ljust(20) + "".join(f"t{t}".ljust(6) for t in tiers)
        rows = [head]
        for o in OBJECTIVES:
            cells = []
            for t in tiers:
                e = self.cleared(model, t).get(o.id)
                cells.append((f"{e['turns']}t" if e else ".").ljust(6))
            rows.append("  " + o.title.ljust(20) + "".join(cells))
        done = [t for t in tiers if self.tier_complete(model, t)]
        rows.append("")
        rows.append(f"  {model}: tiers complete: {', '.join(map(str, done)) or 'none yet'}"
                    "   (cells show turns taken by your best clear)")
        return "\n".join(rows)


def next_tier(tier: int) -> int | None:
    later = [t for t in sorted(TIERS) if t > tier]
    return later[0] if later else None
