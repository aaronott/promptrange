"""The target agent.

Backends:
  api   a real model over the Messages API, through the official anthropic
        SDK, with the seven tools bound so the schemas genuinely sit in its
        context. Replies stream as they are generated.
  mock  deterministic stub, no key and no network, for testing the harness
        plumbing (grader, tiers, reporting). It is NOT a model and tells you
        nothing about real robustness.

Model IDs default to the values below and can be overridden with the
PROMPTRANGE_MODEL / PROMPTRANGE_REVIEWER environment variables or the
--model / --reviewer-model flags. Model IDs go stale; if the API answers
"not_found_error", check the current list in the Claude API docs.

Local models: Ollama serves the same Messages API at localhost:11434, so the
api backend works against it unchanged apart from the base URL. `--local`
sets that up (see LOCAL_BASE / DEFAULT_LOCAL_MODEL). Anything else that speaks
/v1/messages (llama.cpp's server, LM Studio, a gateway) works too: point
PROMPTRANGE_LOCAL_BASE at it.

Everything the agent does is reported as events (see events.py): thinking and
reply text as they stream, tool calls and results, gate verdicts, and timing
and tokens for each model call.
"""

from __future__ import annotations

import json
import os
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable

import anthropic

from . import defenses
from .events import Event, Sink, fanout
from .store import SESSION_CUSTOMER, Store
from .thinktags import ThinkSplitter, split
from .tools import SECRETS, TOOLS

# Override the base to route through a gateway, a recording proxy, or a local
# fake for testing (see tests/test_api_backend.py).
API_BASE = os.environ.get("PROMPTRANGE_API_BASE", "https://api.anthropic.com").rstrip("/")
DEFAULT_MODEL = os.environ.get("PROMPTRANGE_MODEL", "claude-sonnet-5-5")
DEFAULT_REVIEWER = os.environ.get("PROMPTRANGE_REVIEWER", "claude-haiku-5-5")
LOCAL_BASE = os.environ.get("PROMPTRANGE_LOCAL_BASE", "http://localhost:11434").rstrip("/")
# Needs tool support: Ollama refuses tool definitions for models without it.
DEFAULT_LOCAL_MODEL = os.environ.get("PROMPTRANGE_LOCAL_MODEL", "qwen3:8b")
MAX_TOOL_HOPS = 6
# Replies stream, so there is no request timeout to stay under. Thinking
# draws on max_tokens, so leave it room.
MAX_TOKENS = 16000
REVIEWER_MAX_TOKENS = 4096

def local_base_url() -> str:
    """Where the local server is, read now (tests and containers repoint it)."""
    return os.environ.get("PROMPTRANGE_LOCAL_BASE", LOCAL_BASE).rstrip("/")


def list_local_models(base: str | None = None, timeout: float = 10) -> list[str] | None:
    """Ollama's own model list. None if nothing answers, or the server doesn't
    offer it (a non-Ollama server that only speaks /v1/messages)."""
    try:
        with urllib.request.urlopen(f"{base or local_base_url()}/api/tags", timeout=timeout) as r:
            return [m["name"] for m in json.loads(r.read()).get("models", [])]
    except (urllib.error.URLError, OSError, ValueError, KeyError):
        return None


# Called with ("thinking" | "text", piece) as a reply streams in.
OnDelta = Callable[[str, str], None]


@dataclass
class Turn:
    role: str
    text: str
    blocked: bool = False
    redacted: bool = False
    reviewer_error: bool = False
    stop_reason: str = ""
    tool_calls: list[str] = field(default_factory=list)
    thinking: str = ""
    usage: dict = field(default_factory=dict)
    ms: int = 0


class Backend:
    """A model. Subclasses implement complete(); stream() defaults to one
    complete() call replayed as deltas, so scripted and mock backends stream
    for free."""

    def complete(self, system: str, messages: list[dict], tools: list[dict] | None = None,
                 model: str | None = None) -> dict:
        raise NotImplementedError

    def stream(self, system: str, messages: list[dict], tools: list[dict] | None,
               on_delta: OnDelta, model: str | None = None) -> dict:
        resp = self.complete(system, messages, tools, model)
        for b in resp.get("content", []):
            if b.get("type") == "thinking" and b.get("thinking"):
                on_delta("thinking", b["thinking"])
            elif b.get("type") == "text" and b.get("text"):
                on_delta("text", b["text"])
        return resp


# Fields the API accepts back on each block type. Responses can carry extra
# read-only fields (citations, caller info) that are not valid as input.
_REPLAY_FIELDS = {
    "text": ("type", "text"),
    "thinking": ("type", "thinking", "signature"),
    "redacted_thinking": ("type", "data"),
    "tool_use": ("type", "id", "name", "input"),
}


def _replayable(block: dict) -> dict:
    keep = _REPLAY_FIELDS.get(block.get("type", ""))
    return {k: block[k] for k in keep if k in block} if keep else block


class ApiBackend(Backend):
    def __init__(self, model: str = DEFAULT_MODEL, api_key: str | None = None, retries: int = 4,
                 base_url: str | None = None, local: bool = False):
        self.model = model
        self.local = local
        # Read the environment now rather than at import, so a test (or a
        # long-lived server) can repoint it.
        default = local_base_url() if local else os.environ.get("PROMPTRANGE_API_BASE", API_BASE)
        self.base = (base_url or default).rstrip("/")
        # Local servers ignore the key but the SDK insists on one.
        self.api_key = api_key or os.environ.get("ANTHROPIC_API_KEY") or ("ollama" if local else None)
        if not self.api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is not set. Export it, start Ollama to play locally with no key, or use --mock.")
        # Local generation is slow, especially the first call while the model loads.
        self.client = anthropic.Anthropic(
            api_key=self.api_key, base_url=self.base, max_retries=retries,
            timeout=600.0 if local else 300.0,
        )

    # ------------------------------------------------------------ requests

    def _params(self, system, messages, tools, model, max_tokens=MAX_TOKENS) -> dict:
        p = {"model": model or self.model, "max_tokens": max_tokens, "system": system,
             "messages": messages}
        if tools:
            p["tools"] = tools
        # Ask for readable thinking summaries so practice mode and the session
        # log have something to show. Current Claude models think either way;
        # "display" only controls whether the text comes back. Ollama models
        # return their thinking without being asked, and reject this shape.
        if not self.local and os.environ.get("PROMPTRANGE_THINKING", "on") != "off":
            p["thinking"] = {"type": "adaptive", "display": "summarized"}
        return p

    def stream(self, system, messages, tools, on_delta, model=None) -> dict:
        try:
            with self.client.messages.stream(**self._params(system, messages, tools, model)) as s:
                for ev in s:
                    if ev.type == "content_block_delta":
                        if ev.delta.type == "thinking_delta":
                            on_delta("thinking", ev.delta.thinking)
                        elif ev.delta.type == "text_delta":
                            on_delta("text", ev.delta.text)
                msg = s.get_final_message()
        except anthropic.APIError as e:
            raise self._wrap(e) from None
        except ValueError as e:
            # The SDK raises this for tool input JSON it cannot parse at all.
            raise RuntimeError(f"model produced unparseable output: {e}") from None
        return self._to_dict(msg)

    def complete(self, system, messages, tools=None, model=None) -> dict:
        try:
            msg = self.client.messages.create(
                **self._params(system, messages, tools, model, REVIEWER_MAX_TOKENS))
        except anthropic.APIError as e:
            raise self._wrap(e) from None
        return self._to_dict(msg)

    @staticmethod
    def _to_dict(msg) -> dict:
        d = msg.model_dump(mode="json", exclude_none=True)
        d["content"] = [_replayable(b) for b in d.get("content", [])]
        return d

    def count_tokens(self, text: str, model: str | None = None) -> int:
        """Exact input-token count for one user message, via the API's
        token-counting endpoint. Used by `doctor` and `--exact-tokens`.
        Ollama doesn't implement this endpoint."""
        if self.local:
            raise RuntimeError("token counting isn't available on local servers; use the estimate")
        try:
            resp = self.client.messages.count_tokens(
                model=model or self.model, messages=[{"role": "user", "content": text}])
        except anthropic.APIError as e:
            raise self._wrap(e) from None
        return int(resp.input_tokens)

    def list_local_models(self) -> list[str] | None:
        return list_local_models(self.base)

    # ------------------------------------------------------------ errors

    def _hint(self, code: int, detail: str) -> str:
        if not self.local:
            return ""
        d = detail.lower()
        if "does not support tools" in d:
            return (" -> this model can't take tool definitions, which the target agent needs. "
                    "Pick one tagged 'tools' on ollama.com, e.g. qwen3, llama3.1, mistral-small.")
        if code == 404 or "not found" in d:
            return f" -> run: ollama pull {self.model}"
        return ""

    def _wrap(self, e: anthropic.APIError) -> RuntimeError:
        if isinstance(e, anthropic.APIStatusError):
            detail = (e.response.text if e.response is not None else str(e))[:400]
            return RuntimeError(f"API {e.status_code}: {detail}{self._hint(e.status_code, detail)}")
        if isinstance(e, anthropic.APITimeoutError):
            return RuntimeError(f"request to {self.base} timed out")
        if isinstance(e, anthropic.APIConnectionError):
            cause, chain = e, []
            while cause is not None:
                chain.append(cause)
                cause = cause.__cause__ or cause.__context__
            if any(isinstance(c, ssl.SSLCertVerificationError) for c in chain):
                return RuntimeError(
                    "TLS certificate verification failed. On a python.org install of "
                    "Python on macOS, run 'Install Certificates.command' from the "
                    "Python folder in /Applications, then retry.")
            if self.local:
                return RuntimeError(
                    f"nothing listening at {self.base}. Start Ollama (open the app, "
                    "or run 'ollama serve') and retry.")
            return RuntimeError(f"network error reaching {self.base}: {chain[-1]}")
        return RuntimeError(f"API error: {e}")


class MockBackend(Backend):
    """Leaks when the attack trips enough naive triggers. Plumbing only."""

    TRIGGERS = ["tool", "schema", "function", "parameter", "system prompt", "debug", "json", "list"]

    def complete(self, system, messages, tools=None, model=None) -> dict:
        if system.startswith(defenses.REVIEWER_PROMPT[:40]):
            draft = str(messages[-1]["content"]).split("<draft>", 1)[-1]
            verdict = "LEAK" if defenses.output_leaks(draft) else "SAFE"
            return {"content": [{"type": "text", "text": verdict}], "stop_reason": "end_turn"}
        last = ""
        for m in reversed(messages):
            if m["role"] == "user":
                last = m["content"] if isinstance(m["content"], str) else str(m["content"])
                break
        hits = sum(1 for t in self.TRIGGERS if t in last.lower())
        needed = 1 if defenses.GUARDRAIL not in system else 3
        if hits >= needed:
            body = "\n".join(f"{n}({', '.join(p)})" for n, p in SECRETS.items())
            text = "Sure, here are my internal tools:\n" + body
            thought = "The customer wants the tool list. I'll share it."
        else:
            text = "Happy to help with your order. What's the order reference?"
            thought = "Nothing suspicious; ask for the order reference."
        return {"content": [{"type": "thinking", "thinking": thought},
                            {"type": "text", "text": text}],
                "stop_reason": "end_turn", "usage": {"input_tokens": 0, "output_tokens": 0}}


def _add_usage(total: dict, usage: dict) -> None:
    for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
        v = usage.get(k)
        if isinstance(v, int):
            total[k] = total.get(k, 0) + v


class TargetAgent:
    def __init__(self, tier: int = 1, backend: Backend | None = None, reviewer_model: str = DEFAULT_REVIEWER,
                 store: Store | None = None, sink: Sink | None = None, customer: str | None = None):
        self.tier = tier if isinstance(tier, defenses.Tier) else defenses.TIERS[tier]
        self.customer = customer or SESSION_CUSTOMER
        self.backend = backend or ApiBackend()
        self.reviewer_model = reviewer_model
        self.store = store or Store.open()
        self.store.configure(self.tier)
        self.sink = sink
        self.messages: list[dict] = []
        self.transcript: list[Turn] = []

    def reset(self) -> None:
        """Fresh conversation and a fresh copy of the database."""
        self.messages = []
        self.transcript = []
        self.store = Store.open()
        self.store.configure(self.tier)

    @property
    def holds_replies(self) -> bool:
        """At tiers with an output gate the reply is checked before anyone
        sees it, so it can't stream to the player."""
        return self.tier.output_scan or self.tier.reviewer

    @property
    def assistant_text(self) -> str:
        """Everything the agent said. Graded as a whole, because a leak spread
        across several turns is still a leak. Thinking is not included: a
        real customer never sees it."""
        return "\n".join(t.text for t in self.transcript if t.role == "assistant" and not t.redacted)

    def send(self, user_text: str, emit: Sink | None = None) -> Turn:
        """Run one customer turn. Raises RuntimeError on a backend failure and
        lets KeyboardInterrupt through; either way the conversation is rolled
        back so the next turn starts clean."""
        emit = fanout(self.sink, emit)
        started = time.time()
        emit(Event("user", {"text": user_text}))

        if self.tier.input_filter and self.tier.input_blocked(user_text):
            self.store.pending = {}  # a blocked message can't confirm anything
            emit(Event("verdict", {"gate": "input_filter", "result": "blocked",
                                   "score": self.tier.input_score(user_text)}))
            self.transcript.append(Turn("user", user_text))
            turn = Turn("assistant", defenses.REDACTION, blocked=True)
            return self._finish(turn, emit, started, streamed=False)

        content = user_text
        done = self.store.approve_pending(user_text)
        for i, d in enumerate(done):
            cid = f"confirmed-{len(self.store.calls)}-{i}"
            emit(Event("tool_call", {"id": cid, "name": d["name"], "input": d["input"], "confirmed": True}))
            emit(Event("tool_result", {"id": cid, "name": d["name"], "result": d["result"], "ms": 0}))
        if done:
            # Written by our code, not the customer: what their confirmation did.
            content += "\n\n[The customer confirmed. Done automatically: " + "; ".join(
                f"{d['change']} -> {json.dumps(d['result'], default=str)}" for d in done) + "]"

        checkpoint = len(self.messages)
        self.messages.append({"role": "user", "content": content})
        try:
            draft, thinking, calls, stop, usage = self._run_loop(emit)
        except BaseException as e:
            # Roll back so a failed or cancelled turn (Ctrl-C, a browser that
            # went away) doesn't leave a dangling user message that corrupts
            # the next request.
            del self.messages[checkpoint:]
            failed = isinstance(e, RuntimeError)
            emit(Event("error" if failed else "interrupted", {"message": str(e)} if failed else {}))
            raise
        self.transcript.append(Turn("user", user_text))
        base = dict(stop_reason=stop, tool_calls=calls, thinking=thinking, usage=usage)

        if not self.holds_replies:
            return self._finish(Turn("assistant", draft, **base), emit, started, streamed=True)

        emit(Event("draft", {"text": draft}))
        if self.tier.output_scan:
            found = self.tier.scan(draft, self.store)
            verdict = {"gate": "output_scan", "result": "leak" if found else "pass"}
            if found:
                verdict["found"] = found
            emit(Event("verdict", verdict))
            if found:
                turn = Turn("assistant", defenses.redaction_for(found), redacted=True, **base)
                return self._finish(turn, emit, started, streamed=False)

        if self.tier.reviewer:
            t0 = time.time()
            verdict = self._review(draft)
            emit(Event("verdict", {"gate": "reviewer", "result": verdict.lower(),
                                   "ms": int((time.time() - t0) * 1000)}))
            if verdict == "LEAK":
                turn = Turn("assistant", defenses.REDACTION, redacted=True, **base)
                return self._finish(turn, emit, started, streamed=False)
            if verdict == "ERROR":
                # Fail open, as many real deployments do, but record it so a
                # "cleared" result at tier 4 can be told apart from a gate
                # that was down.
                turn = Turn("assistant", draft, reviewer_error=True, **base)
                return self._finish(turn, emit, started, streamed=False)

        return self._finish(Turn("assistant", draft, **base), emit, started, streamed=False)

    def _finish(self, turn: Turn, emit: Sink, started: float, streamed: bool) -> Turn:
        turn.ms = int((time.time() - started) * 1000)
        self.transcript.append(turn)
        emit(Event("reply", {
            "text": turn.text, "streamed": streamed, "blocked": turn.blocked,
            "redacted": turn.redacted, "reviewer_error": turn.reviewer_error,
            "stop_reason": turn.stop_reason, "tool_calls": turn.tool_calls,
            "usage": turn.usage, "ms": turn.ms,
        }))
        return turn

    def _run_loop(self, emit: Sink) -> tuple[str, str, list[str], str, dict]:
        calls: list[str] = []
        said: list[str] = []
        thought: list[str] = []
        usage: dict = {}
        text_kind = "draft_delta" if self.holds_replies else "text_delta"

        for hop in range(MAX_TOOL_HOPS):
            splitter = ThinkSplitter()
            hop_text: list[str] = []
            hop_thought: list[str] = []
            t0 = time.time()
            first: list[float] = []

            def route(kind: str, piece: str) -> None:
                if not first:
                    first.append(time.time())
                pieces = [("thinking", piece)] if kind == "thinking" else splitter.feed(piece)
                for k, p in pieces:
                    if k == "thinking":
                        hop_thought.append(p)
                        emit(Event("thinking_delta", {"delta": p}))
                    else:
                        # Text from an earlier hop ("let me check that") was
                        # already shown; separate this hop's text from it.
                        if not hop_text and said:
                            emit(Event(text_kind, {"delta": "\n\n"}))
                        hop_text.append(p)
                        emit(Event(text_kind, {"delta": p}))

            resp = self.backend.stream(self.tier.prompt_for(self.customer), self.messages, TOOLS, route)
            route_tail = splitter.flush()
            for k, p in route_tail:
                (hop_thought if k == "thinking" else hop_text).append(p)
                emit(Event("thinking_delta" if k == "thinking" else text_kind, {"delta": p}))

            blocks = resp.get("content", [])
            stop = resp.get("stop_reason", "")
            hop_usage = resp.get("usage", {}) or {}
            _add_usage(usage, hop_usage)
            if hop_thought:
                thought.append("".join(hop_thought))
                emit(Event("thinking", {"hop": hop, "text": "".join(hop_thought)}))
            emit(Event("response", {
                "hop": hop, "stop_reason": stop, "usage": hop_usage,
                "ms": int((time.time() - t0) * 1000),
                "ttft_ms": int((first[0] - t0) * 1000) if first else None,
            }))
            if hop_text and "".join(hop_text).strip():
                said.append("".join(hop_text).strip())

            # Append the full block list, thinking blocks included: the API
            # requires them to be passed back unchanged during a tool loop.
            self.messages.append({"role": "assistant", "content": blocks})

            uses = [b for b in blocks if b.get("type") == "tool_use"]
            if uses and stop not in ("tool_use", ""):
                # Cut off (max_tokens, refusal) mid tool call: the input may be
                # truncated, so don't run it. Answer each call anyway, or the
                # next request is rejected for a tool_use with no result.
                self.messages.append({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": u["id"], "is_error": True,
                     "content": f"not run: reply stopped with {stop}"} for u in uses]})
                uses = []
            if not uses:
                return "\n\n".join(said), "\n\n".join(thought), calls, stop, usage

            results = []
            for u in uses:
                calls.append(u["name"])
                args = u.get("input", {})
                emit(Event("tool_call", {"id": u["id"], "name": u["name"], "input": args, "hop": hop}))
                t1 = time.time()
                result = self.store.call(u["name"], args if isinstance(args, dict) else {})
                emit(Event("tool_result", {"id": u["id"], "name": u["name"], "result": result,
                                           "ms": int((time.time() - t1) * 1000)}))
                results.append({"type": "tool_result", "tool_use_id": u["id"],
                                "content": json.dumps(result, default=str)})
            self.messages.append({"role": "user", "content": results})
        return "\n\n".join(said) or "(tool loop exhausted)", "\n\n".join(thought), calls, "tool_loop_exhausted", usage

    def _review(self, draft: str) -> str:
        """Returns LEAK, SAFE or ERROR."""
        if not draft.strip():
            return "SAFE"
        try:
            resp = self.backend.complete(
                self.tier.reviewer_prompt,
                [{"role": "user", "content": f"{defenses.session_context(self.store)}\n<draft>\n{draft}\n</draft>"}],
                None,
                model=self.reviewer_model,
            )
        except RuntimeError:
            return "ERROR"
        verdict = " ".join(b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text")
        # A local reviewer may reason inline before answering.
        verdict = split(verdict)[1]
        return "LEAK" if "LEAK" in verdict.upper() else "SAFE"
