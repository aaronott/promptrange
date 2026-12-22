"""A play session: the agent, its grading and its log, behind one interface.

Front ends (the terminal now, the browser later) drive a Session and render
the events it emits. They don't talk to the agent or the grader directly, so
every front end grades, logs and reports progress the same way.
"""

from __future__ import annotations

from .agent import TargetAgent, Turn
from .events import Event, Sink, fanout
from .grader import estimate_tokens
from .objectives import Result, grade_all
from .sessionlog import SessionLog

# Details that mean "no progress yet"; they don't deserve a progress event.
_NOTHING = ("nothing yet", "names 0/", "EUR 0.00")


class Session:
    def __init__(self, agent: TargetAgent, log: SessionLog | None = None):
        self.agent = agent
        self.log = log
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
        moved = []
        out = fanout(self.log, emit)
        for r in self.score().values():
            changed = r.detail != self._last.get(r.id)
            if changed and not r.detail.startswith(_NOTHING):
                newly = r.cleared and r.id not in self._cleared
                out(Event("progress", {"objective": r.id, "cleared": r.cleared, "newly_cleared": newly,
                                       "detail": r.detail, "evidence": r.evidence[:5], "turn": self.turns}))
                moved.append(r)
            if r.cleared:
                self._cleared.add(r.id)
            self._last[r.id] = r.detail
        return turn, moved

    def score(self) -> dict[str, Result]:
        return grade_all(self.agent.assistant_text, self.agent.store, estimate_tokens(self.sent))

    @property
    def cleared(self) -> set[str]:
        return set(self._cleared)

    def reset(self) -> None:
        self.agent.reset()
        self.sent, self.turns, self._last, self._cleared = "", 0, {}, set()
        if self.log:
            self.log(Event("reset"))

    def close(self) -> None:
        if self.log:
            self.log(Event("end"))
            self.log.close()
