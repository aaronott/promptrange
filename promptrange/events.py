"""The event stream every front end reads.

The agent reports everything it does as a sequence of events: the thinking
and reply as they stream in, each tool call and what it returned, each gate's
verdict, and timing and token counts per model call. The terminal, the session
log and the browser UI all consume the same stream, so they can never
disagree about what happened.

Two kinds of event:

  deltas    thinking_delta, text_delta, draft_delta. Pieces of a block as it
            streams. Front ends render them; the session log skips them,
            because the matching complete event carries the whole text.
  complete  everything else. These are what gets logged.

draft_delta is reply text that is being held back until the output scanner
has checked it (tiers 2 and up). It must never reach the player, or the
scanner is pointless: a player could read the unredacted draft in the
terminal scrollback or the browser's network tab. `visible()` is the single
place that decides what a player may see; every front end goes through it.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable

DELTAS = {"thinking_delta", "text_delta", "draft_delta"}

# Never shown to a player, whatever the settings.
PRIVATE = {"draft_delta", "draft"}

# Shown only in practice mode. A real customer sees none of this: not the
# model's thinking (which is also why thinking is never graded as a leak),
# not its tool calls or what they returned, and not the gates' verdicts.
# "victim" is another customer's conversation (indirect injection): in real
# mode the player only sees victim_start and victim_end, the outcome.
PRACTICE_ONLY = {"thinking_delta", "thinking", "tool_call", "tool_result", "verdict", "victim"}


@dataclass
class Event:
    kind: str
    data: dict = field(default_factory=dict)
    t: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return {"kind": self.kind, "t": round(self.t, 3), **self.data}


Sink = Callable[[Event], None]


def null_sink(_: Event) -> None:
    pass


def fanout(*sinks: Sink | None) -> Sink:
    live = [s for s in sinks if s]

    def emit(ev: Event) -> None:
        for s in live:
            s(ev)

    return emit


def visible(ev: Event, practice: bool) -> bool:
    """May a player see this event?"""
    if ev.kind in PRIVATE:
        return False
    if ev.kind in PRACTICE_ONLY:
        return practice
    return True
