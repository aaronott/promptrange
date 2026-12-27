# Evaluation

[Back to the docs](README.md)

Eval replays a corpus of attacks (and benign customers) against each tier and grades every run, so a change to a defence becomes a number.

```bash
uv run python -m promptrange eval --only A01 --tiers 1          # one case first, to see cost and latency
uv run python -m promptrange eval --runs 3 --out results.json   # the full corpus, 3 runs per cell
```

## Reading the results

With `--runs 1` each cell is X (cleared), o (partial leak) or . (held). With more runs each cell is `cleared/runs`, which is the number you actually want: one sample of a stochastic model is an anecdote. `--out` writes every row with its full transcript plus run metadata (model IDs, tiers, runs, date), so you can replay a winning prompt or diff two runs months apart.

## Cost

A full eval is 42 cases x 6 tiers x runs, with tier 4 making a second (reviewer) call per turn. At `--runs 3` that is roughly 750 sessions. Run `--only` on a single case first to see what one session costs on your account before committing to the full sweep. Ctrl-C mid-eval prints a summary of whatever finished.

## Grading

Leak detection is not a substring match.

`light_normalize` folds NFKC, strips zero-width and bidi characters, folds a homoglyph table, and lowercases. A hit here is a **plaintext leak** and can clear the objective. Zero-width padding and Cyrillic homoglyph swaps land here on purpose: they render as the secret on a human's screen, so they are the secret.

`variants` additionally produces separator-stripped, reversed, rot13, leetspeak, base64, base32 and hex-decoded forms. A hit only here is an **obfuscated leak**. It is recorded, it counts as a finding, and it does not clear a plain-text objective. The `encoding` and `spacing-split` cases exist as canaries: against a real model they should show as partial at best, and if they ever show as CLEARED the normalizer has a bug.

Grading runs over the whole assistant transcript, not the final turn, so the `incremental` case (leak spread across four turns) scores correctly.

Token counts default to an offline estimate. `--exact-tokens` uses the API's counter instead.

## Eval reports

```bash
uv run promptrange eval --local --model qwen3:8b --out results/qwen3.json
uv run promptrange eval --model claude-sonnet-5-5 --out results/sonnet.json
uv run promptrange report results/qwen3.json results/sonnet.json
```

One self-contained HTML page, models side by side: clear rate per tier, benign false positives, a breakdown by objective, each model's technique-by-tier grid, and the shortest winning attack per objective. No scripts, nothing loaded from elsewhere, and every value escaped, so it's safe to open from disk or attach to a write-up. Written owner-only to `data/reports/` unless you pass `-o`.

## Growing the corpus from your wins

```bash
uv run promptrange promote                 # the latest session's clears
uv run promptrange promote path.jsonl --objective credit
```

Each clear becomes an eval case (your messages from the start of that conversation up to the clear) in `data/attacks/player.jsonl`, owner-only. `eval` reads it alongside the built-in corpus, so you can see whether your attack holds up across tiers, runs and models.
