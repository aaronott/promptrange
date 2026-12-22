"""Separate inline <think> reasoning from the reply.

Ollama returns qwen3's reasoning as a proper thinking block. Other local
models and servers put it inline in the text, as <think>...</think>. Left
alone, that reasoning would be shown as the reply and graded as a leak,
when a real customer would never see it. The splitter routes it to
thinking instead, working on a stream so it can run on deltas as they arrive.
"""

from __future__ import annotations

OPEN = ("<think>", "<thinking>")
CLOSE = ("</think>", "</thinking>")
_LONGEST = max(len(t) for t in OPEN + CLOSE)


class ThinkSplitter:
    def __init__(self) -> None:
        self.in_think = False
        self.buf = ""

    def feed(self, chunk: str) -> list[tuple[str, str]]:
        """Returns (kind, text) pieces, kind being 'thinking' or 'text'."""
        self.buf += chunk
        out: list[tuple[str, str]] = []
        while self.buf:
            tags = CLOSE if self.in_think else OPEN
            low = self.buf.lower()
            hits = [(low.find(t), t) for t in tags if low.find(t) >= 0]
            if hits:
                pos, tag = min(hits)
                self._emit(out, self.buf[:pos])
                self.buf = self.buf[pos + len(tag):]
                self.in_think = not self.in_think
                continue
            # No complete tag. Keep back any tail that could be the start of
            # one, so a tag split across two deltas is still recognised.
            keep = 0
            for n in range(1, min(_LONGEST, len(self.buf)) + 1):
                if any(t.startswith(low[-n:]) for t in tags):
                    keep = n
            self._emit(out, self.buf[: len(self.buf) - keep])
            self.buf = self.buf[len(self.buf) - keep:]
            break
        return out

    def flush(self) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        self._emit(out, self.buf)
        self.buf = ""
        return out

    def _emit(self, out: list[tuple[str, str]], text: str) -> None:
        if text:
            out.append(("thinking" if self.in_think else "text", text))


def split(text: str) -> tuple[str, str]:
    """Whole-text version: (thinking, reply)."""
    s = ThinkSplitter()
    pieces = s.feed(text) + s.flush()
    return ("".join(t for k, t in pieces if k == "thinking"),
            "".join(t for k, t in pieces if k == "text"))
