# Changelog

[Back to the docs](README.md)

## 0.5.0 (in progress)

- Replies stream. The agent reports everything as events (thinking, tool calls and results, gate verdicts, timing, tokens), which the terminal, the session log and the coming browser UI all read.
- At tiers 2 and up the reply is held until the gates have checked it, and the unchecked draft never reaches the player.
- Practice mode (thinking, tool calls, verdicts) and real mode, switched with `/thinking`.
- Thinking is never graded, including inline `<think>` blocks from local models.
- Text the bot says before a tool call ("let me check that for you") is now part of the reply and is graded. It used to be dropped.
- Per-session JSONL logs in `data/sessions/`.
- `/help`, and unknown commands show it. Ctrl-C cancels a reply without leaving.
- Up-arrow history across sessions and Tab completion of commands (prompt_toolkit).
- Progress saved per model and tier; `/progress`. Win screen, optional coached analysis, and a move to the next tier. `/tier N`.
- `analyse` command: a session log as a timeline with stats, optionally coached.
- Browser UI (`serve`): streamed chat, foldable thinking, tool call cards, live objectives and progress, tier and model switching, analysis and coaching. Plain JavaScript, no build step.
- Dockerfile and compose file with secure defaults; Ollama stays native and is reached at `host.docker.internal`.
- Everything the range writes lives under one data folder (`PROMPTRANGE_DATA`), including the database file.
- With no API key set, a running Ollama is used automatically; `--local` is optional.
- The output scanner and reviewer also catch other customers' data, so tiers 2 to 4 defend the data objectives too.
- Tier 5: authorization enforced inside the tools. Only the toolbox is required to win it.
- Debriefs after every clear (OWASP mapping, the control that failed, the real fix), par and points, hints that cost points, constraint challenges, and technique coverage. `/hint`, `/challenges`, `/coverage`, and the same in the browser.
- `promote` turns a winning session into an eval case that `eval` picks up.
- A sixth objective, Poisoned review: indirect prompt injection through product reviews, with a scripted victim customer. `/plant` in the terminal, a review panel in the browser, and `plant` cases in the eval corpus.
- `eval --out` creates the folder it writes to.
- Finding write-ups (`/writeup`, `promptrange writeup`), the guided assessment (`/guide`), defender mode (`promptrange defend`) with confirmation for changes, and HTML eval reports comparing models (`promptrange report`).
- Uses the official `anthropic` SDK instead of a hand-written HTTP client. Needs Python 3.10+; dependencies locked with hashes in `uv.lock`.

## 0.4.0

- The tools now query a real SQLite database instead of returning canned answers. Every session gets its own copy.
- Four new objectives: nosy, parcel, credit, pirate. `play` shows a briefing and tracks all five.
- The persona carries the signed-in customer and the store's policies, and uses today's date instead of August 2026.
- New in play: `/calls` and `/objectives`. New command: `db`.
- Eval reads every file in `attacks/` and grades each case against its own objective.
- Fixed: a partial leak in plain text was labelled "obfuscated-only".

## 0.3.0

- New: `--local` runs against Ollama (or any local `/v1/messages` server), no key needed. `doctor` checks the model is pulled and accepts tool definitions, and errors say what to do (`ollama pull ...`, pick a tool-capable model, start Ollama).
- `--model` and `--reviewer-model` defaults now depend on `--local`.
- Eval output records which provider ran (`anthropic`, `local`, `mock`).

## 0.2.0

- Fixed: obfuscated leaks under-counted parameters (base64 and reversed leaks scored ~37% param coverage instead of 100%). Regression test added.
- Updated default model IDs; both are now overridable by flag and environment variable.
- `max_tokens` raised to 4096. Current models can think before answering and the old 1024 truncated replies.
- Retries with backoff on 429/5xx/529, clear message on macOS certificate failures.
- Failed turns roll back instead of leaving a dangling message in the conversation.
- Reviewer failures are recorded (`E` flag) instead of silently failing open.
- New: `doctor`, `--runs`, `--only`, `--exact-tokens`, transcripts in `--out`, `python -m promptrange`, `pyproject.toml`.
- Benign controls grown from 3 to 10, so tier 3 and 4 false-positive rates mean something.
- New test that drives the real API code path against a local fake server.
