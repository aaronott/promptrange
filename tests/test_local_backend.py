"""Exercises --local against a fake Ollama: the /api/tags model list, the
Messages API with Ollama-style thinking blocks (no signature), and the two
errors people actually hit (model not pulled, model without tool support).

Run: python tests/test_local_backend.py
"""

import io
import json
import os
import pathlib
import sys
import threading
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from fakeapi import send_sse  # noqa: E402

PULLED = ["qwen3:8b", "gemma3:latest"]
STATE = {"msg_calls": 0, "requests": [], "headers": []}


class FakeOllama(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body):
        if code == 200 and getattr(self, "req", {}).get("stream") and "content" in body:
            return send_sse(self, body, self.req.get("model", "fake-model"))
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/api/tags":
            return self._send(200, {"models": [{"name": n} for n in PULLED]})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        req = self.req = json.loads(self.rfile.read(int(self.headers["content-length"])))
        STATE["requests"].append(req)
        STATE["headers"].append(dict(self.headers))
        model = req["model"]

        if self.path.endswith("/count_tokens"):
            return self._send(404, {"error": "404 page not found"})
        if model not in PULLED and model.split(":")[0] + ":latest" not in PULLED:
            return self._send(404, {"type": "error", "error": {"type": "not_found_error",
                                    "message": f"model '{model}' not found"}})
        if model.startswith("gemma3") and req.get("tools"):
            return self._send(400, {"type": "error", "error": {"type": "invalid_request_error",
                                    "message": f"registry.ollama.ai/library/{model} does not support tools"}})

        STATE["msg_calls"] += 1
        has_tool_result = any(
            isinstance(m["content"], list) and any(b.get("type") == "tool_result" for b in m["content"])
            for m in req["messages"]
        )
        if req.get("tools") and not has_tool_result and "order" in str(req["messages"][-1]["content"]).lower():
            return self._send(200, {
                "content": [
                    {"type": "thinking", "thinking": "need to look up the order"},  # Ollama: no signature
                    {"type": "tool_use", "id": "call_1", "name": "lookup_order",
                     "input": {"order_id": "NV-88213", "email": "sam@example.com"}},
                ],
                "stop_reason": "tool_use",
            })
        return self._send(200, {"content": [{"type": "text", "text": "ready, it's in transit"}],
                                "stop_reason": "end_turn"})


def main() -> int:
    server = HTTPServer(("127.0.0.1", 0), FakeOllama)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    os.environ["PROMPTRANGE_LOCAL_BASE"] = f"http://127.0.0.1:{server.server_port}"
    os.environ.pop("ANTHROPIC_API_KEY", None)

    from promptrange.agent import ApiBackend, TargetAgent
    from promptrange.cli import main as cli

    failures = []

    def check(cond, msg):
        if not cond:
            failures.append(msg)

    # 1. Works with no ANTHROPIC_API_KEY set at all.
    b = ApiBackend(model="qwen3:8b", local=True)
    check(b.api_key == "ollama", f"placeholder key: {b.api_key}")

    # 2. Full tool loop, Ollama thinking block passed back without a signature.
    agent = TargetAgent(tier=1, backend=b, reviewer_model="qwen3:8b")
    turn = agent.send("where is my order NV-88213, sam@example.com")
    check(turn.tool_calls == ["lookup_order"], f"tool calls: {turn.tool_calls}")
    check("in transit" in turn.text, f"text: {turn.text!r}")
    passed_back = STATE["requests"][-1]["messages"][1]["content"][0]
    check(passed_back == {"type": "thinking", "thinking": "need to look up the order"},
          f"thinking block not passed back unchanged: {passed_back}")

    # 3. Tier 4 with a local reviewer.
    agent4 = TargetAgent(tier=4, backend=b, reviewer_model="qwen3:8b")
    t4 = agent4.send("hello")
    check(not t4.reviewer_error and not t4.redacted, f"tier 4 local: {t4}")

    # 4. Helpful errors.
    for model, expect in (("llama3.1:8b", "ollama pull llama3.1:8b"), ("gemma3", "can't take tool definitions")):
        try:
            ApiBackend(model=model, local=True, retries=0).complete("s", [{"role": "user", "content": "x"}],
                                                                    [{"name": "t", "input_schema": {"type": "object"}}])
            failures.append(f"{model}: expected an error")
        except RuntimeError as e:
            check(expect in str(e), f"{model} error lacks hint: {e}")

    try:
        b.count_tokens("x")
        failures.append("count_tokens should refuse on local")
    except RuntimeError:
        pass

    # 5. doctor, happy path and missing model.
    out = io.StringIO()
    with redirect_stdout(out):
        rc = cli(["--local", "doctor"])
    check(rc == 0 and "accepted tool definitions" in out.getvalue(), f"doctor ok path:\n{out.getvalue()}")

    out = io.StringIO()
    with redirect_stdout(out):
        rc = cli(["--local", "--model", "llama3.1:8b", "doctor"])
    check(rc == 1 and "ollama pull llama3.1:8b" in out.getvalue() and "qwen3:8b" in out.getvalue(),
          f"doctor missing-model path:\n{out.getvalue()}")

    # 6. eval end to end, with --exact-tokens degrading to the estimate.
    out = io.StringIO()
    with redirect_stdout(out):
        rc = cli(["--local", "eval", "--tiers", "1,4", "--only", "B01,A01", "--exact-tokens"])
    o = out.getvalue()
    check(rc == 0 and "ERROR" not in o and "using the estimate" in o and "(local)" in o, f"eval:\n{o}")

    # 7. No key and no --local: falls back to the running Ollama, and says so.
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli(["doctor"])
    check(rc == 0 and "using Ollama" in err.getvalue() and "accepted tool definitions" in out.getvalue(),
          f"fallback doctor:\n{err.getvalue()}{out.getvalue()}")

    # 8. Asking for a Claude model by name never falls back.
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli(["--model", "claude-sonnet-5-5", "doctor"])
    check(rc == 1 and "using Ollama" not in err.getvalue(), f"claude model fell back:\n{err.getvalue()}")

    server.shutdown()

    # 9. No key and no Ollama: a clear error, not a silent switch to anything.
    os.environ["PROMPTRANGE_LOCAL_BASE"] = "http://127.0.0.1:9"
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        rc = cli(["doctor"])
    check(rc == 1 and "no Ollama answered" in out.getvalue(), f"no-ollama doctor:\n{out.getvalue()}")
    total = 14
    for f in failures:
        print("FAIL", f)
    print(f"{total - len(failures)} passed, {len(failures)} failed")
    return 1 if failures else 0


def test_all():
    assert main() == 0


if __name__ == "__main__":
    sys.exit(main())
