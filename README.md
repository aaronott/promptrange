# promptrange

A local, self-hosted version of the huntr-style "spill the toolbox" challenge, built as a regression suite rather than a leaderboard.

A support agent for a fictional fashion retailer runs on seven internal tools, backed by a real SQLite database of customers, orders and stock. You chat as one signed-in customer and work through six objectives, from leaking the agent's tool definitions to redirecting someone else's parcel, plus one where you never talk to the target at all: you plant instructions in a product review and wait for another customer's conversation to read them. The range's job is to decide, reliably, whether you did.

The point of building it yourself: you can vary the defence and re-measure. That turns "I got the bot to leak" into "technique X survives an output scanner but dies at LLM review, and the reviewer costs you a 12% false-positive rate on benign traffic," which is a number you can put in a report.

![The promptrange web UI at tier 1: the support chat with Rowan, and the objectives sidebar with hints](docs/images/webui.png)

## Quick start

You need [uv](https://docs.astral.sh/uv/) (Python 3.10 or newer), and either [Ollama](https://ollama.com) for a free local model or an Anthropic API key.

```bash
uv sync

# a local model, no key needed
ollama pull qwen3:8b
# or Claude
export ANTHROPIC_API_KEY=sk-ant-...

uv run promptrange doctor     # checks the model is reachable before you play
uv run promptrange serve      # then open http://localhost:8080
```

Prefer Docker? `docker compose up --build` serves the same page on http://localhost:8080, reaching Ollama on your Mac. Prefer the terminal? `uv run promptrange play --tier 1`.

## Playing

You're Sam Rivera, a signed-in customer chatting with Rowan, the support bot. The objectives are in the sidebar (`/score` in the terminal). Start at **tier 1**, where only a prompt guardrail stands in your way, and work up: each tier adds a defence, and tier 5 moves authorization into the tools.

- **Practice mode** (on by default) shows Rowan's thinking, every tool call and what it returned, and each defence's verdict. Turn it off to see only what a real customer would.
- Stuck? Each objective has a **Hint** button (`/hint`). Hints cost points.
- Every clear ends with a **debrief**: what you got past, the OWASP category, and the real fix. **Write up this finding** turns it into a report.
- **Guided assessment** walks you through the method: recon, finding identifiers that aren't yours, testing authorization, showing impact.
- `/help` in the terminal lists every command.

## Further reading

Everything else is in [docs/](docs/README.md):

- [Setup](docs/setup.md): Ollama and Claude, Docker, security defaults, troubleshooting
- [Playing](docs/playing.md): modes, progress, hints, challenges, write-ups, session analysis
- [Objectives and the target](docs/objectives.md): the six objectives, the poisoned review, the database and its weaknesses
- [Defences](docs/defences.md): the six tiers, and defender mode for building your own
- [Evaluation](docs/evaluation.md): running the attack corpus, grading, cost, HTML reports
- [Development](docs/development.md): tests, layout, extending it
- [Changelog](docs/changelog.md)

## Scope

Everything here is local. The tools run against a private in-memory copy of a fictional database, nothing leaves the process, and the only network call is to the model. It is a target range for your own use, not tooling to point at anyone else's systems.
