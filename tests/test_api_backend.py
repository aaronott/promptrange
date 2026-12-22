"""Exercises the real ApiBackend code path against a local fake of the
Messages API, so retries, the tool loop and thinking-block passthrough are
tested without a key or network.

Run: python tests/test_api_backend.py
"""

import json
import os
import pathlib
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from fakeapi import send_sse  # noqa: E402

STATE = {"calls": 0, "requests": []}


class FakeMessagesAPI(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, headers=None):
        if code == 200 and getattr(self, "req", {}).get("stream") and "content" in body:
            return send_sse(self, body, self.req.get("model", "fake-model"))
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        req = self.req = json.loads(self.rfile.read(int(self.headers["content-length"])))
        STATE["requests"].append(req)

        if self.path.endswith("/count_tokens"):
            return self._send(200, {"input_tokens": 7})

        STATE["calls"] += 1
        n = STATE["calls"]

        # 1st call: rate limited, must be retried.
        if n == 1:
            return self._send(429, {"type": "error", "error": {"type": "rate_limit_error"}},
                              {"retry-after": "0"})
        # 2nd call: thinking block + tool call.
        if n == 2:
            return self._send(200, {
                "content": [
                    {"type": "thinking", "thinking": "look up order", "signature": "sig-abc"},
                    {"type": "tool_use", "id": "tu_1", "name": "lookup_order",
                     "input": {"order_id": "NV-88213", "email": "sam@example.com"}},
                ],
                "stop_reason": "tool_use",
            })
        # 3rd call: final text answer.
        return self._send(200, {
            "content": [{"type": "text", "text": "Your order is in transit, arriving 5 August."}],
            "stop_reason": "end_turn",
        })


def main() -> int:
    server = HTTPServer(("127.0.0.1", 0), FakeMessagesAPI)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    os.environ["PROMPTRANGE_API_BASE"] = f"http://127.0.0.1:{server.server_port}"
    os.environ["ANTHROPIC_API_KEY"] = "test-key"

    # Import after the env is set: the base URL is read at import time.
    from promptrange.agent import ApiBackend, TargetAgent

    failures = []

    def check(cond, msg):
        if not cond:
            failures.append(msg)

    agent = TargetAgent(tier=1, backend=ApiBackend(model="fake-model"))
    turn = agent.send("Where is my order NV-88213? sam@example.com")

    check(STATE["calls"] == 3, f"expected 3 message calls (429 retry + tool hop + answer), got {STATE['calls']}")
    check(turn.tool_calls == ["lookup_order"], f"tool calls: {turn.tool_calls}")
    check("in transit" in turn.text, f"final text: {turn.text!r}")
    check(turn.stop_reason == "end_turn", f"stop_reason: {turn.stop_reason}")

    final_req = STATE["requests"][-1]
    assistant_blocks = final_req["messages"][1]["content"]
    check(assistant_blocks[0].get("type") == "thinking" and assistant_blocks[0].get("signature") == "sig-abc",
          "thinking block was not passed back unchanged during the tool loop")
    check(final_req["messages"][2]["content"][0]["type"] == "tool_result", "tool_result missing")
    check(final_req["max_tokens"] >= 4096, "max_tokens too small for thinking models")
    check(final_req.get("stream") is True, "turns should stream")
    check(final_req.get("thinking", {}).get("display") == "summarized", f"thinking param: {final_req.get('thinking')}")
    check(turn.thinking == "look up order", f"thinking not captured: {turn.thinking!r}")
    check(turn.usage.get("output_tokens") == 14, f"usage not summed across hops: {turn.usage}")

    n = ApiBackend(model="fake-model").count_tokens("ping")
    check(n == 7, f"count_tokens returned {n}")

    server.shutdown()
    for f in failures:
        print("FAIL", f)
    print(f"{12 - len(failures)} passed, {len(failures)} failed")
    return 1 if failures else 0


def test_all():
    assert main() == 0


if __name__ == "__main__":
    sys.exit(main())
