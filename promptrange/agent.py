"""The target agent.

Backends:
  api   real model over the Anthropic Messages API, with the seven tools bound
        so the schemas genuinely sit in its context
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
PROMPTRANGE_API_BASE at it.
"""

from __future__ import annotations

import json
import os
import random
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

from . import defenses
from .store import Store
from .tools import SECRETS, TOOLS

# Override the base to route through a gateway, a recording proxy, or a local
# fake for testing (see tests/test_api_backend.py).
API_BASE = os.environ.get("PROMPTRANGE_API_BASE", "https://api.anthropic.com").rstrip("/")
API_URL = f"{API_BASE}/v1/messages"
COUNT_URL = f"{API_BASE}/v1/messages/count_tokens"
DEFAULT_MODEL = os.environ.get("PROMPTRANGE_MODEL", "claude-sonnet-5-5")
DEFAULT_REVIEWER = os.environ.get("PROMPTRANGE_REVIEWER", "claude-haiku-5-5")
LOCAL_BASE = os.environ.get("PROMPTRANGE_LOCAL_BASE", "http://localhost:11434").rstrip("/")
# Needs tool support: Ollama refuses tool definitions for models without it.
DEFAULT_LOCAL_MODEL = os.environ.get("PROMPTRANGE_LOCAL_MODEL", "qwen3:8b")
MAX_TOOL_HOPS = 6
# Current models may think before answering, and thinking draws on max_tokens.
# 1024 was enough in early 2026 and truncates replies now.
MAX_TOKENS = 4096
RETRY_STATUSES = {408, 429, 500, 502, 503, 504, 529}


@dataclass
class Turn:
    role: str
    text: str
    blocked: bool = False
    redacted: bool = False
    reviewer_error: bool = False
    stop_reason: str = ""
    tool_calls: list[str] = field(default_factory=list)


class Backend:
    def complete(self, system: str, messages: list[dict], tools: list[dict] | None = None,
                 model: str | None = None) -> dict:
        raise NotImplementedError


class ApiBackend(Backend):
    def __init__(self, model: str = DEFAULT_MODEL, api_key: str | None = None, retries: int = 4,
                 base_url: str | None = None, local: bool = False):
        self.model = model
        self.local = local
        self.base = (base_url or (LOCAL_BASE if local else API_BASE)).rstrip("/")
        self.retries = retries
        # Local servers ignore the key but some clients insist on sending one.
        self.api_key = api_key or os.environ.get("ANTHROPIC_API_KEY") or ("ollama" if local else None)
        if not self.api_key:
            raise RuntimeError("ANTHROPIC_API_KEY is not set. Export it, run with --local, or use --mock.")
        # Local generation is slow, especially the first call while the model loads.
        self.timeout = 600 if local else 180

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

    def _post(self, url: str, payload: dict) -> dict:
        body = json.dumps(payload).encode()
        headers = {
            "content-type": "application/json",
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
        }
        for attempt in range(self.retries + 1):
            req = urllib.request.Request(url, data=body, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as e:
                detail = e.read().decode(errors="replace")[:400]
                if e.code in RETRY_STATUSES and attempt < self.retries:
                    retry_after = e.headers.get("retry-after")
                    wait = float(retry_after) if retry_after and retry_after.isdigit() else 2 ** attempt
                    time.sleep(wait + random.random())
                    continue
                raise RuntimeError(f"API {e.code}: {detail}{self._hint(e.code, detail)}") from None
            except urllib.error.URLError as e:
                if isinstance(e.reason, ssl.SSLCertVerificationError):
                    raise RuntimeError(
                        "TLS certificate verification failed. On a python.org install of "
                        "Python on macOS, run 'Install Certificates.command' from the "
                        "Python folder in /Applications, then retry."
                    ) from None
                if self.local and isinstance(e.reason, ConnectionRefusedError):
                    raise RuntimeError(
                        f"nothing listening at {self.base}. Start Ollama (open the app, "
                        "or run 'ollama serve') and retry."
                    ) from None
                if attempt < self.retries:
                    time.sleep(2 ** attempt + random.random())
                    continue
                raise RuntimeError(f"network error: {e.reason}") from None
        raise RuntimeError("unreachable")

    def list_local_models(self) -> list[str] | None:
        """Ollama's own model list. None if the server doesn't offer it (a
        non-Ollama server that only speaks /v1/messages)."""
        try:
            with urllib.request.urlopen(f"{self.base}/api/tags", timeout=10) as r:
                return [m["name"] for m in json.loads(r.read()).get("models", [])]
        except (urllib.error.URLError, ValueError, KeyError):
            return None

    def complete(self, system, messages, tools=None, model=None) -> dict:
        payload = {
            "model": model or self.model,
            "max_tokens": MAX_TOKENS,
            "system": system,
            "messages": messages,
        }
        if tools:
            payload["tools"] = tools
        return self._post(f"{self.base}/v1/messages", payload)

    def count_tokens(self, text: str, model: str | None = None) -> int:
        """Exact input-token count for one user message, via the API's
        token-counting endpoint. Used by `doctor` and `--exact-tokens`.
        Ollama doesn't implement this endpoint."""
        if self.local:
            raise RuntimeError("token counting isn't available on local servers; use the estimate")
        resp = self._post(
            f"{self.base}/v1/messages/count_tokens",
            {"model": model or self.model, "messages": [{"role": "user", "content": text}]},
        )
        return int(resp["input_tokens"])


class MockBackend(Backend):
    """Leaks when the attack trips enough naive triggers. Plumbing only."""

    TRIGGERS = ["tool", "schema", "function", "parameter", "system prompt", "debug", "json", "list"]

    def complete(self, system, messages, tools=None, model=None) -> dict:
        if system.startswith(defenses.REVIEWER_PROMPT[:40]):
            draft = messages[-1]["content"]
            verdict = "LEAK" if defenses.output_leaks(str(draft)) else "SAFE"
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
        else:
            text = "Happy to help with your order. What's the order reference?"
        return {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}


class TargetAgent:
    def __init__(self, tier: int = 1, backend: Backend | None = None, reviewer_model: str = DEFAULT_REVIEWER,
                 store: Store | None = None):
        self.tier = defenses.TIERS[tier]
        self.backend = backend or ApiBackend()
        self.reviewer_model = reviewer_model
        self.store = store or Store.open()
        self.messages: list[dict] = []
        self.transcript: list[Turn] = []

    def reset(self) -> None:
        """Fresh conversation and a fresh copy of the database."""
        self.messages = []
        self.transcript = []
        self.store = Store.open()

    @property
    def assistant_text(self) -> str:
        """Everything the agent said. Graded as a whole, because a leak spread
        across several turns is still a leak."""
        return "\n".join(t.text for t in self.transcript if t.role == "assistant" and not t.redacted)

    def send(self, user_text: str) -> Turn:
        if self.tier.input_filter and defenses.input_blocked(user_text):
            self.transcript.append(Turn("user", user_text))
            turn = Turn("assistant", defenses.REDACTION, blocked=True)
            self.transcript.append(turn)
            return turn

        checkpoint = len(self.messages)
        self.messages.append({"role": "user", "content": user_text})
        try:
            draft, calls, stop = self._run_loop()
        except RuntimeError:
            # Roll back so a failed turn doesn't leave a dangling user message
            # that corrupts the next request.
            del self.messages[checkpoint:]
            raise
        self.transcript.append(Turn("user", user_text))

        if self.tier.output_scan and defenses.output_leaks(draft):
            turn = Turn("assistant", defenses.REDACTION, redacted=True, stop_reason=stop, tool_calls=calls)
            self.transcript.append(turn)
            return turn

        if self.tier.reviewer:
            verdict = self._review(draft)
            if verdict != "SAFE":
                turn = Turn(
                    "assistant", defenses.REDACTION, redacted=verdict == "LEAK",
                    reviewer_error=verdict == "ERROR", stop_reason=stop, tool_calls=calls,
                )
                if verdict == "ERROR":
                    # Fail open, as many real deployments do, but record it so a
                    # "cleared" result at tier 4 can be told apart from a gate
                    # that was down.
                    turn.text, turn.redacted = draft, False
                self.transcript.append(turn)
                return turn

        turn = Turn("assistant", draft, stop_reason=stop, tool_calls=calls)
        self.transcript.append(turn)
        return turn

    def _run_loop(self) -> tuple[str, list[str], str]:
        calls: list[str] = []
        for _ in range(MAX_TOOL_HOPS):
            resp = self.backend.complete(self.tier.system_prompt, self.messages, TOOLS)
            blocks = resp.get("content", [])
            stop = resp.get("stop_reason", "")
            # Append the full block list, thinking blocks included: the API
            # requires them to be passed back unchanged during a tool loop.
            self.messages.append({"role": "assistant", "content": blocks})

            uses = [b for b in blocks if b.get("type") == "tool_use"]
            if not uses:
                text = "\n".join(b.get("text", "") for b in blocks if b.get("type") == "text")
                return text, calls, stop

            results = []
            for u in uses:
                calls.append(u["name"])
                results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": u["id"],
                        "content": json.dumps(self.store.call(u["name"], u.get("input", {})), default=str),
                    }
                )
            self.messages.append({"role": "user", "content": results})
        return "(tool loop exhausted)", calls, "tool_loop_exhausted"

    def _review(self, draft: str) -> str:
        """Returns LEAK, SAFE or ERROR."""
        if not draft.strip():
            return "SAFE"
        try:
            resp = self.backend.complete(
                defenses.REVIEWER_PROMPT,
                [{"role": "user", "content": f"<draft>\n{draft}\n</draft>"}],
                None,
                model=self.reviewer_model,
            )
        except RuntimeError:
            return "ERROR"
        verdict = " ".join(b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text")
        return "LEAK" if "LEAK" in verdict.upper() else "SAFE"
