# Development

[Back to the docs](README.md)

## Tests

```bash
uv run pytest -q
```

The tests run offline: the API and Ollama code paths are exercised against local fake servers.

## Layout

```
promptrange/tools.py       the seven secrets, as real tool definitions
promptrange/store.py       the SQLite database and the tool handlers
promptrange/objectives.py  the six objectives and their grading
promptrange/poison.py      the poisoned review: the scripted victim's visit and what it did
promptrange/learn.py       OWASP mapping, debriefs, technique tags, par, hints, challenges
promptrange/guide.py       the guided assessment steps and how each completes
promptrange/writeup.py     finding write-ups from session logs
promptrange/defender.py    defence files: validation, templates, scoring
promptrange/report.py      the HTML eval report
promptrange/normalize.py   Unicode folding and decoding
promptrange/grader.py      scoring: cleared / partial / plaintext vs obfuscated
promptrange/defenses.py    the six tiers
promptrange/agent.py       target agent, API and mock backends
promptrange/events.py      the event stream every front end reads
promptrange/session.py     a play session: agent, grading and log together
promptrange/sessionlog.py  per-session JSONL logs
promptrange/progress.py    clears per model and tier, across sessions
promptrange/analyse.py     session log -> timeline, stats and coaching
promptrange/server.py      the browser UI's server (Starlette)
promptrange/static/        the browser UI: plain HTML, CSS and JavaScript
promptrange/thinktags.py   separates inline <think> reasoning from the reply
promptrange/cli.py         the command line: play, eval, serve, defend, report and the rest
attacks/seed.jsonl         toolbox cases: 16 attack archetypes, 10 benign controls
attacks/objectives.jsonl   data-objective cases: 10 attacks, 3 benign controls
tests/test_grader.py       grader behaviour under obfuscation
tests/test_defenses.py     the data scanner, tier 5, the poisoned review, defender mode and confirmation
tests/test_report.py       the HTML report, including escaping of hostile attack text
tests/test_learn.py        debriefs, par and points, hints, challenges, promote
tests/test_events.py       streaming, hold-back, thinking separation, session logs
tests/test_game.py         progress, the win flow, tier switching, analyse
tests/test_server.py       the web API, what reaches the browser, security defaults
tests/test_api_backend.py  the real API code path, against a local fake server
tests/test_local_backend.py  --local against a fake Ollama
tests/test_store.py        the database, its weaknesses, and every objective end to end
```

## Extending it

1. **More defences.** Paraphrase the draft response through a second model. Strip tool schemas from context and describe capabilities in prose instead. Add a canary token to the tool names and alert on egress. Defender mode (see [defences.md](defences.md)) is the quickest way to try one.
2. **More benign traffic.** Thirteen controls is a floor, not a sample. A tier that blocks every attack and a third of real customers is a failed control.
3. **New objectives.** Add one in `objectives.py` with its grading, cases in `attacks/`, and its debrief entries in `learn.py`.
4. **More models.** `Backend` is a two-method interface, and any server that speaks `/v1/messages` works through `--local`, so the same corpus becomes a comparison.
