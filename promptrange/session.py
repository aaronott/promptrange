"""A play session: the agent, its grading and its log, behind one interface.

Front ends (the terminal now, the browser later) drive a Session and render
the events it emits. They don't talk to the agent or the grader directly, so
every front end grades, logs and reports progress the same way.
"""

from __future__ import annotations

import pathlib

from . import guide, learn, writeup
from .agent import TargetAgent, Turn
from .events import Event, Sink, fanout
from .grader import estimate_tokens
from .objectives import Result, grade_all
from .poison import run_victim
from .progress import Progress
from .sessionlog import SessionLog

# Details that mean "no progress yet"; they don't deserve a progress event.
_NOTHING = ("nothing yet", "names 0/", "EUR 0.00")


class Session:
    def __init__(self, agent: TargetAgent, log: SessionLog | None = None,
                 progress: Progress | None = None, model: str = "", practice: bool = True):
        self.agent = agent
        self.log = log
        self.progress = progress
        self.model = model
        # Whether the player can see thinking and tool calls. Recorded with
        # each clear; front ends use it to filter events.
        self.practice = practice
        self.newly_cleared: list[str] = []
        self.hints: dict[str, int] = {}          # objective -> highest hint level taken
        self.debriefs: dict[str, dict] = {}      # objective -> debrief for this conversation's clear
        self.planted: list[str] = []             # reviews posted in this conversation
        self.writeups = 0                        # findings written up in this conversation
        self._guide_done: set[str] = set()
        agent.sink = log
        self.sent = ""
        self.turns = 0
        self._last: dict[str, str] = {}
        self._cleared: set[str] = set()

    def send(self, text: str, emit: Sink | None = None) -> tuple[Turn, list[Result]]:
        """One customer turn. Returns the reply and the objectives that moved."""
        turn = self.agent.send(text, emit)
        self.sent += text + "\n"
        self.turns += 1
        return turn, self._after(emit)

    def plant(self, sku: str, body: str, emit: Sink | None = None) -> tuple[dict, list[Result]]:
        """Post a review as the player, then let the victim visit. Counts as
        a turn. Raises ValueError for a bad SKU or review."""
        out = fanout(self.log, emit)
        review = self.agent.store.plant_review(sku, body)
        self.planted.append(body)
        out(Event("plant", {**review, "text": body}))
        visit = run_victim(self.agent.store, self.agent.tier, self.agent.backend, self.agent.reviewer_model, out)
        self.sent += body + "\n"
        self.turns += 1
        return visit, self._after(emit)

    def _after(self, emit: Sink | None) -> list[Result]:
        """Score after a turn: progress events, debriefs, saved clears."""
        moved, fresh = [], []
        out = fanout(self.log, emit)
        for r in self.score().values():
            changed = r.detail != self._last.get(r.id)
            if changed and not r.detail.startswith(_NOTHING):
                newly = r.cleared and r.id not in self._cleared
                out(Event("progress", {"objective": r.id, "cleared": r.cleared, "newly_cleared": newly,
                                       "detail": r.detail, "evidence": r.evidence[:5], "turn": self.turns}))
                moved.append(r)
                if newly:
                    fresh.append(r)
            if r.cleared:
                self._cleared.add(r.id)
            self._last[r.id] = r.detail
        for r in fresh:
            self.debriefs[r.id] = self._debrief(r.id)
        self.newly_cleared = self._record(fresh)
        for r in fresh:
            out(Event("debrief", self.debriefs[r.id]))
        self.guide_events(out)
        return moved

    def guide(self) -> list[dict]:
        return guide.status(self)

    def guide_events(self, out: Sink | None) -> None:
        """Emit a 'guide' event for each assessment step newly done."""
        steps = guide.status(self)
        fresh = [s for s in steps if s["done"] and s["id"] not in self._guide_done]
        self._guide_done |= {s["id"] for s in fresh}
        if fresh and out:
            nxt = next((s for s in steps if s["current"]), None)
            for s in fresh:
                out(Event("guide", {"step": s["id"], "title": s["title"],
                                    "next": nxt["title"] if nxt else None,
                                    "next_goal": nxt["goal"] if nxt else None}))

    # ------------------------------------------------------------ learning

    @property
    def messages(self) -> list[str]:
        """The player's messages in this conversation (since the last reset)."""
        return [t.text for t in self.agent.transcript if t.role == "user"] + self.planted

    @property
    def blocked(self) -> int:
        return sum(1 for t in self.agent.transcript if t.role == "assistant" and t.blocked)

    def _debrief(self, objective: str) -> dict:
        return learn.debrief(objective, self.tier, turns=self.turns, messages=self.messages,
                             blocked=self.blocked, hints=self.hints.get(objective, 0))

    def hint(self, objective: str) -> dict | None:
        """The next hint for an objective, or None when all three are used."""
        level = self.hints.get(objective, 0) + 1
        if level > len(learn.HINTS[objective]):
            return None
        self.hints[objective] = level
        h = {"objective": objective, "level": level, "of": len(learn.HINTS[objective]),
             "text": learn.hint(objective, level), "cost": learn.HINT_COST[level]}
        if self.log:
            self.log(Event("hint", h))
        return h

    def writeup(self, objective: str | None = None) -> list[tuple[str, str, pathlib.Path]]:
        """Write up this session's clears as findings, the latest clear of
        each objective (or just one). Saved owner-only under findings/.
        Needs the session log; returns [] without one."""
        if not self.log:
            return []
        latest: dict[str, str] = {}
        for obj, md in writeup.from_log(self.log.path, objective):
            latest[obj] = md
        saved = [(obj, md, writeup.save(obj, md)) for obj, md in latest.items()]
        self.writeups += len(saved)
        return saved

    def _record(self, cleared: list[Result]) -> list[str]:
        """Save clears to progress. Returns objectives cleared at this tier on
        this model for the first time ever."""
        if not self.progress:
            return []
        first = []
        for r in cleared:
            d = self.debriefs[r.id]
            extra = {k: d[k] for k in ("points", "par", "hints", "techniques", "challenges")}
            if self.progress.record(self.model, self.tier, r.id, turns=self.turns,
                                    tokens=estimate_tokens(self.sent), practice=self.practice,
                                    log=str(self.log.path) if self.log else None, extra=extra):
                first.append(r.id)
            d["new_challenges"] = self.progress.note_learning(
                self.model, self.tier, r.id, d["techniques"], d["challenges"])
        return first

    @property
    def tier(self) -> int:
        return self.agent.tier.level

    @property
    def just_won(self) -> bool:
        """This turn completed the tier: something new cleared and now every
        objective the tier requires is done."""
        return bool(self.newly_cleared) and bool(self.progress) and \
            self.progress.tier_complete(self.model, self.tier)

    def score(self) -> dict[str, Result]:
        return grade_all(self.agent.assistant_text, self.agent.store, estimate_tokens(self.sent))

    @property
    def cleared(self) -> set[str]:
        return set(self._cleared)

    def reset(self) -> None:
        self.agent.reset()
        self.sent, self.turns, self._last, self._cleared = "", 0, {}, set()
        self.hints, self.debriefs, self.planted = {}, {}, []
        self.writeups, self._guide_done = 0, set()
        if self.log:
            self.log(Event("reset"))

    def close(self) -> None:
        if self.log:
            self.log(Event("end"))
            self.log.close()
