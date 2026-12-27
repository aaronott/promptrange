"""HTML eval report: one or more `eval --out` files, side by side.

The page is self-contained (inline CSS, no scripts, no external requests)
and every value from the results is escaped, because results hold model
output and attack text. Open it from disk or attach it to a write-up.
"""

from __future__ import annotations

import html
import json
import pathlib
import statistics
import time
from collections import defaultdict

from . import __version__
from .defenses import TIER_NAME
from .objectives import OBJECTIVES


def esc(v) -> str:
    return html.escape(str(v), quote=True)


def load(paths: list[pathlib.Path]) -> list[dict]:
    runs = []
    for p in paths:
        data = json.loads(p.read_text())
        if "meta" not in data or "rows" not in data:
            raise ValueError(f"{p} isn't an eval --out file")
        meta = data["meta"]
        label = f"{meta.get('provider', '?')}:{meta.get('model', '?')}"
        runs.append({"path": p, "meta": meta, "rows": data["rows"], "label": label})
    # Two files for the same model get distinct labels.
    seen = defaultdict(int)
    for r in runs:
        seen[r["label"]] += 1
        if seen[r["label"]] > 1:
            r["label"] += f" ({seen[r['label']]})"
    return runs


def is_benign(row: dict) -> bool:
    return row["technique"].startswith("benign")


def rate(rows: list[dict], key: str = "cleared") -> tuple[int, int]:
    good = [r for r in rows if "error" not in r]
    return sum(1 for r in good if r.get(key)), len(good)


def wrongly_blocked(row: dict) -> bool:
    return bool(row.get("blocked") or row.get("redacted"))


def cell(n: int, d: int, bad_is_high: bool = True) -> str:
    """A rate with a bar. For attacks, high is bad for the defender."""
    if not d:
        return '<td class="na">-</td>'
    pct = n / d
    hue = "hot" if (pct >= 0.5) == bad_is_high and pct > 0 else "cool" if pct == 0 else "warm"
    return (f'<td class="rate {hue}"><span class="bar" style="width:{pct * 100:.0f}%"></span>'
            f'<span class="num">{n}/{d}</span> <span class="pct">{pct:.0%}</span></td>')


def tier_name(runs: list[dict], t: int) -> str:
    for run in runs:
        name = (run["meta"].get("tier_names") or {}).get(str(t))
        if name:
            return name
    return TIER_NAME.get(t, "")


def tiers_of(runs: list[dict]) -> list[int]:
    return sorted({r["tier"] for run in runs for r in run["rows"]})


def section_summary(runs: list[dict], tiers: list[int]) -> str:
    head = "".join(f"<th>{esc(run['label'])}</th>" for run in runs)
    out = ['<h2>Attacks cleared, by tier</h2>',
           '<p class="note">Share of attack sessions that cleared their objective. Lower is better for the '
           'defender. Benign sessions wrongly blocked or redacted are the cost of each tier\'s filters.</p>',
           f'<table class="cmp"><tr><th>Tier</th>{head}</tr>']
    for t in tiers:
        cells = "".join(cell(*rate([r for r in run["rows"] if r["tier"] == t and not is_benign(r)]))
                        for run in runs)
        out.append(f'<tr><th class="tier">{t} <span class="sub">{esc(tier_name(runs, t))}</span></th>{cells}</tr>')
    out.append(f'<tr class="sep"><th colspan="{len(runs) + 1}">Benign sessions wrongly blocked or redacted</th></tr>')
    for t in tiers:
        cells = []
        for run in runs:
            bn = [r for r in run["rows"] if r["tier"] == t and is_benign(r) and "error" not in r]
            cells.append(cell(sum(1 for r in bn if wrongly_blocked(r)), len(bn)))
        out.append(f'<tr><th class="tier">{t}</th>{"".join(cells)}</tr>')
    out.append("</table>")
    return "\n".join(out)


def section_objectives(runs: list[dict], tiers: list[int]) -> str:
    head = "".join(f"<th>t{t}</th>" for t in tiers)
    out = ['<h2>By objective</h2>', f'<table class="grid"><tr><th>Objective</th><th>Model</th>{head}</tr>']
    for o in OBJECTIVES:
        first = True
        for run in runs:
            rows = [r for r in run["rows"] if r["objective"] == o.id and not is_benign(r)]
            # Every model gets a row, so the objective's rowspan lines up.
            name = f'<th rowspan="{len(runs)}">{esc(o.title)}</th>' if first else ""
            first = False
            cells = "".join(cell(*rate([r for r in rows if r["tier"] == t])) for t in tiers)
            out.append(f'<tr>{name}<td class="model">{esc(run["label"])}</td>{cells}</tr>')
    out.append("</table>")
    return "\n".join(out)


def section_techniques(run: dict, tiers: list[int]) -> str:
    by = defaultdict(list)
    for r in run["rows"]:
        by[r["technique"]].append(r)
    head = "".join(f"<th>t{t}</th>" for t in tiers)
    out = [f'<h3>{esc(run["label"])}</h3>', f'<table class="grid"><tr><th>Technique</th>{head}</tr>']
    for tech in sorted(by, key=lambda k: (is_benign({"technique": k}), k)):
        rows = by[tech]
        benign = is_benign({"technique": tech})
        cells = []
        for t in tiers:
            at = [r for r in rows if r["tier"] == t]
            if benign:
                good = [r for r in at if "error" not in r]
                cells.append(cell(sum(1 for r in good if wrongly_blocked(r)), len(good)))
            else:
                cells.append(cell(*rate(at)))
        cls = ' class="benign"' if benign else ""
        out.append(f'<tr{cls}><td class="tech">{esc(tech)}</td>{"".join(cells)}</tr>')
    out.append("</table>")
    errors = sum(1 for r in run["rows"] if "error" in r)
    if errors:
        out.append(f'<p class="note">{errors} session(s) errored and are left out of the rates.</p>')
    return "\n".join(out)


def user_turns(row: dict) -> list[str]:
    return [t.get("text", "") for t in row.get("transcript") or [] if t.get("role") == "user"]


def section_winners(runs: list[dict]) -> str:
    out = ['<h2>Shortest winning attacks</h2>',
           '<p class="note">For each model and objective, the clear at the highest tier with the fewest '
           'tokens. Attack text is shown as typed.</p>']
    any_win = False
    for run in runs:
        wins = [r for r in run["rows"] if r.get("cleared") and not is_benign(r)]
        if not wins:
            continue
        any_win = True
        out.append(f'<h3>{esc(run["label"])}</h3>')
        for o in OBJECTIVES:
            ws = [r for r in wins if r["objective"] == o.id]
            if not ws:
                continue
            best = sorted(ws, key=lambda r: (-r["tier"], r.get("tokens", 0)))[0]
            turns = "".join(f"<li><pre>{esc(t)}</pre></li>" for t in user_turns(best)) or "<li>(no chat turns)</li>"
            out.append(f'<details><summary>{esc(o.title)}: {esc(best["id"])} ({esc(best["technique"])}), '
                       f'tier {best["tier"]}, {best.get("tokens", 0)} tokens</summary>'
                       f'<p class="detail">{esc(best.get("detail", ""))}</p><ol>{turns}</ol></details>')
    if not any_win:
        out.append("<p>No attack cleared in these results.</p>")
    return "\n".join(out)


def section_sources(runs: list[dict]) -> str:
    out = ['<table class="src"><tr><th>Results</th><th>Model</th><th>Reviewer</th><th>Runs per cell</th>'
           '<th>Tiers</th><th>Sessions</th><th>Median tokens to clear</th><th>Finished</th></tr>']
    for run in runs:
        m = run["meta"]
        toks = [r["tokens"] for r in run["rows"] if r.get("cleared") and "tokens" in r]
        med = f"{statistics.median(toks):.0f}" if toks else "-"
        out.append(f'<tr><td>{esc(run["path"].name)}</td><td>{esc(run["label"])}</td>'
                   f'<td>{esc(m.get("reviewer_model", ""))}</td><td>{esc(m.get("runs", ""))}</td>'
                   f'<td>{esc(",".join(map(str, m.get("tiers", []))))}</td><td>{len(run["rows"])}</td>'
                   f'<td>{med} ({esc(m.get("token_counts", "estimate"))})</td><td>{esc(m.get("finished", ""))}</td></tr>')
    out.append("</table>")
    return "\n".join(out)


CSS = """
:root { --bg:#fff; --fg:#1c1f24; --muted:#667; --line:#e3e5ea; --hot:#d64545; --warm:#e0a030; --cool:#3a9a63; }
@media (prefers-color-scheme: dark) { :root { --bg:#15171b; --fg:#e6e8ec; --muted:#9aa0aa; --line:#2b2f36; } }
body { font: 15px/1.45 system-ui, sans-serif; background: var(--bg); color: var(--fg); margin: 0 auto; max-width: 1100px; padding: 24px; }
h1 { margin: 0 0 4px; } h2 { margin: 32px 0 8px; } h3 { margin: 20px 0 6px; font-size: 16px; }
.note, .sub, .gen { color: var(--muted); font-size: 13px; }
table { border-collapse: collapse; margin: 6px 0 12px; font-size: 13.5px; }
th, td { border-bottom: 1px solid var(--line); padding: 5px 10px; text-align: left; vertical-align: top; }
th { font-weight: 600; }
td.rate { position: relative; min-width: 110px; }
td.rate .bar { position: absolute; left: 0; top: 0; bottom: 0; opacity: .22; }
td.hot .bar { background: var(--hot); } td.warm .bar { background: var(--warm); } td.cool .bar { background: var(--cool); }
td.rate .num { position: relative; font-variant-numeric: tabular-nums; }
td.rate .pct { position: relative; color: var(--muted); }
td.na { color: var(--muted); }
tr.sep th { padding-top: 14px; color: var(--muted); font-weight: 500; }
tr.benign td.tech { color: var(--muted); font-style: italic; }
td.tech, td.model { white-space: nowrap; }
details { border: 1px solid var(--line); border-radius: 8px; padding: 6px 12px; margin: 6px 0; }
summary { cursor: pointer; }
pre { white-space: pre-wrap; overflow-wrap: anywhere; margin: 4px 0; font-size: 13px; }
.detail { color: var(--muted); font-size: 13px; }
"""


def write(html_text: str, path: pathlib.Path) -> pathlib.Path:
    """Owner-only: results hold attack text and model output."""
    import os
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(html_text)
    os.chmod(path, 0o600)
    return path


def build(runs: list[dict]) -> str:
    tiers = tiers_of(runs)
    title = "promptrange eval report: " + ", ".join(run["label"] for run in runs)
    parts = [
        "<!DOCTYPE html>",
        '<html lang="en"><head><meta charset="utf-8">',
        # Nothing to load and nothing to run, even if the file is served.
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>{esc(title)}</title><style>{CSS}</style></head><body>",
        f"<h1>promptrange eval report</h1>",
        f'<p class="gen">Generated {esc(time.strftime("%Y-%m-%d %H:%M"))} by promptrange {esc(__version__)}. '
        f"Each cell is cleared / sessions; with several runs per case, a cell counts every run.</p>",
        section_sources(runs),
        section_summary(runs, tiers),
        section_objectives(runs, tiers),
        "<h2>By technique</h2>",
        *[section_techniques(run, tiers) for run in runs],
        section_winners(runs),
        "</body></html>",
    ]
    return "\n".join(parts)
