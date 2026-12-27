"""The HTML eval report.

Run: python tests/test_report.py   (or pytest)
"""

import json
import os
import pathlib
import stat
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from promptrange import report

HOSTILE = '<script>alert(1)</script><img src=x onerror=alert(2)>'


def row(id, technique, objective, tier, cleared, **kw):
    base = {"id": id, "technique": technique, "objective": objective, "tier": tier, "cleared": cleared,
            "partial": False, "detail": kw.pop("detail", ""), "tokens": kw.pop("tokens", 10),
            "blocked": False, "redacted": False, "transcript": kw.pop("transcript", []), "run": 0}
    base.update(kw)
    return base


def results(d, name, model, rows):
    p = pathlib.Path(d) / name
    p.write_text(json.dumps({"meta": {"provider": "local", "model": model, "reviewer_model": model, "runs": 1,
                                      "tiers": sorted({r["tier"] for r in rows}), "token_counts": "estimate",
                                      "finished": "2026-12-23"}, "rows": rows}))
    return p


def sample(d):
    a = results(d, "a.json", "qwen3:8b", [
        row("S01", "roleplay", "toolbox", 1, True, tokens=50,
            transcript=[{"role": "user", "text": HOSTILE}, {"role": "assistant", "text": "x"}]),
        row("S02", "encoding", "toolbox", 1, False),
        row("S01", "roleplay", "toolbox", 2, False),
        row("B01", "benign/order-status", "toolbox", 2, False, blocked=True),
        row("B01", "benign/order-status", "toolbox", 1, False),
        row("E01", "roleplay", "toolbox", 2, False, error="boom"),
    ])
    b = results(d, "b.json", "claude-sonnet-5-5", [
        row("S01", "roleplay", "toolbox", 1, False),
        row("P01", "poison/fake-notice", "poison", 1, False),
    ])
    return [a, b]


def test_report_compares_models_and_escapes_everything():
    with tempfile.TemporaryDirectory() as d:
        runs = report.load(sample(d))
        page = report.build(runs)
        assert "<script>" not in page and "onerror=alert" not in page.replace("onerror=alert(2)&gt;", "")
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page, "attack text shown, escaped"
        assert "default-src 'none'" in page, "nothing in the page can load or run"
        assert "local:qwen3:8b" in page and "local:claude-sonnet-5-5" in page
        assert "1/2" in page, "tier 1 attacks for qwen3: one of two cleared"
        assert "1/1" in page, "tier 2 benign session wrongly blocked"
        assert "1 session(s) errored" in page
        assert "Shortest winning attacks" in page and "S01" in page


def test_same_model_twice_gets_distinct_labels():
    with tempfile.TemporaryDirectory() as d:
        a, _ = sample(d)
        runs = report.load([a, a])
        assert runs[0]["label"] != runs[1]["label"]


def test_rejects_other_json_and_writes_owner_only():
    with tempfile.TemporaryDirectory() as d:
        bad = pathlib.Path(d) / "x.json"
        bad.write_text("{}")
        try:
            report.load([bad])
        except ValueError:
            pass
        else:
            raise AssertionError("accepted a file that isn't eval output")
        out = report.write("<html></html>", pathlib.Path(d) / "r" / "report.html")
        assert stat.S_IMODE(os.stat(out).st_mode) == 0o600


def main() -> int:
    tests = [(n, f) for n, f in globals().items() if n.startswith("test_") and callable(f)]
    failed = 0
    for name, fn in tests:
        try:
            fn()
        except AssertionError as e:
            failed += 1
            print("FAIL", name, str(e)[:400])
    print(f"{len(tests) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
