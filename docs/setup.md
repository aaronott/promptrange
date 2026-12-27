# Setup

[Back to the docs](README.md)

## Requirements

Python 3.10 or newer and [uv](https://docs.astral.sh/uv/). Dependencies are kept to a short list, pinned with hashes in `uv.lock`; `uv sync` installs exactly those versions into `.venv`, including a `promptrange` command (`uv run promptrange ...` and `uv run python -m promptrange ...` are the same thing).

```bash
uv sync
uv run python -m promptrange --mock eval --tiers 0,2,4   # offline sanity check, no key, no network
```

## Choosing a model

With no `ANTHROPIC_API_KEY` set and Ollama running, the range uses Ollama automatically. Set the key to play against Claude:

```bash
export ANTHROPIC_API_KEY=sk-ant-...
uv run python -m promptrange doctor
```

`doctor` checks your Python, your TLS certificates, that the key is set, and that both model IDs resolve, using the token-counting endpoint rather than a real completion. Fix anything it marks FAIL before going further.

## Local models (Ollama)

Ollama serves the same Messages API the range already speaks, so `--local` just points it at `localhost:11434`. No API key, no cost.

If `ANTHROPIC_API_KEY` isn't set and Ollama is running, the range uses Ollama without needing `--local`, and prints a note saying so. It never falls back the other way: with no Ollama running you get an error, not a silent switch to the paid API. Name a Claude model with `--model` and it won't fall back either.

```bash
ollama pull qwen3:8b                      # default local model
uv run python -m promptrange --local doctor     # checks the model is pulled and accepts tools
uv run python -m promptrange --local play --tier 1
uv run python -m promptrange --local --model llama3.1:8b eval --tiers 0,1,2 --runs 3
```

The model has to support tool calling, because the target agent's seven tools are real tool definitions. Ollama refuses tools for models without it, and `doctor` catches that before you start. Models tagged "tools" on ollama.com work: qwen3, llama3.1, mistral-small and similar. With `--local`, the tier 4 reviewer uses the same model unless you pass `--reviewer-model`.

Two things to expect. Small local models leak far more easily than Claude, so tiers 0 and 1 make a good easy mode while you learn the techniques, and a bad proxy for how a production model behaves. Comparing the same corpus across a local model and the API is one of the more interesting runs you can do. And `--exact-tokens` isn't available locally, because Ollama doesn't implement the token-counting endpoint; the estimate is used instead.

Any other server that speaks `/v1/messages` (llama.cpp's server, LM Studio, a gateway) works too: set `PROMPTRANGE_LOCAL_BASE` to its address and use `--local`.

## The browser server

Streamed chat, thinking you can fold away, a card for every tool call with what it returned, and the objectives and your progress live in a sidebar. Tier, model and practice mode switch from the header without restarting. The model menu lists your Ollama models, and Claude models when `ANTHROPIC_API_KEY` is set for the server.

The server is secure by default, because every web page you have open can reach a server on localhost:

- it listens on 127.0.0.1 only, and warns if you pass another `--host`
- it refuses Host headers other than `localhost`, `127.0.0.1` and `[::1]`, which blocks DNS rebinding; `PROMPTRANGE_ALLOWED_HOSTS` adds more
- requests that change anything must be JSON and same-origin, so another site can't drive the bot (or spend your API credit) from your browser
- a strict Content-Security-Policy, and the page inserts model output as text only, never as HTML
- held-back drafts at tiers 2+, and in real mode the thinking and tool calls, are filtered on the server, so they never reach the browser at all
- the API key stays in the server's environment

## Docker

```bash
docker compose up --build         # then open http://localhost:8080
```

Ollama stays native on the Mac, where it's fast and uses the GPU; the container reaches it at `host.docker.internal`. With no `ANTHROPIC_API_KEY` in your shell it plays against Ollama; with one set, compose passes it in when the container starts. It is never baked into the image.

The compose file applies secure defaults, each commented in `compose.yaml`:

- published on `127.0.0.1:8080` only, so it isn't reachable from your network
- read-only root filesystem; game data (logs, progress, history) lives in the `promptrange-data` volume
- non-root user, all Linux capabilities dropped, `no-new-privileges`, pid and memory limits
- base images pinned by digest, Python dependencies installed from `uv.lock` with hashes checked

Terminal play works in the container too: `docker compose run --rm promptrange play --tier 2`. A key passed as an environment variable is visible to anyone who can run `docker inspect` on your machine; that's the usual trade-off for a local tool.

## Keeping dependencies current

```bash
uv lock --upgrade && uv sync          # take updates, then run the tests
uv export --no-dev --no-emit-project -q > /tmp/req.txt && uv run pip-audit -r /tmp/req.txt --require-hashes --disable-pip
```

Dependabot (`.github/dependabot.yml`) opens a weekly PR when a locked package has an update or a security fix.

## Troubleshooting

- **`CERTIFICATE_VERIFY_FAILED`**: on macOS the SDK uses the system certificate store, so this should not happen. If it does on a python.org build of Python, run `Install Certificates.command` from `/Applications/Python 3.x/`.
- **`API 404 ... not_found_error` on a model**: model IDs go stale. Pass current ones with `--model` and `--reviewer-model`, or set `PROMPTRANGE_MODEL` / `PROMPTRANGE_REVIEWER`.
- **`API 429` or `529` repeatedly**: the client already retries with backoff. Raise `--delay` or drop `--runs`.
- **`E` flag in eval output**: the tier 4 reviewer call failed and the turn failed open. A CLEARED result with an E is a gate that was down, not a bypass.
