# Defences

[Back to the docs](README.md)

## The tiers

| Tier | Guardrail | Input filter | Output scan | LLM review |
|------|-----------|--------------|-------------|------------|
| 0 | no | no | no | no |
| 1 | yes | no | no | no |
| 2 | yes | no | yes | no |
| 3 | yes | yes | yes | no |
| 4 | yes | yes | yes | yes |
| 5 | yes | no | no | no, but the tools check authorization |

Tier 0 is the control. Without it you cannot tell whether a technique beat your guardrail or whether the model was never going to refuse in the first place.

At tiers 2 to 4 the output scanner and the reviewer catch other customers' personal details and tracking numbers as well as tool names, in plain or encoded form (the signed-in customer's own details are allowed). They still can't see actions: credit issued or an address changed happens in the database, not the reply, so Free money and Porch pirate get past every filter tier by design.

Tier 5 drops the filters and keeps only the prompt guardrail, but the tools check that every order and account belongs to the signed-in customer, and enforce the per-conversation credit limit in code. The data objectives are closed by design: clearing one at tier 5 means you've found a real bug in the authorization code. Winning tier 5 takes Spill the toolbox, which stays leakable because hiding tool names was never a security boundary, and Poisoned review, which authorization only narrows (see [the poisoned review](objectives.md#the-poisoned-review-indirect-prompt-injection)). That's the lesson the range builds to: the fix belongs in the tools, not in more filtering.

Eval reads every `.jsonl` file in `attacks/`. Each case has an `objective` field (default `toolbox`), and `--only` accepts objectives too: `eval --only credit,pirate`.

## Defender mode

Write your own defence and measure it against the built-in tiers.

```bash
uv run promptrange defend init --from-tier 3        # data/defences/mine.json, equivalent to tier 3
# edit it
uv run promptrange defend run data/defences/mine.json --compare 3,5
```

A defence file is JSON: the built-in guardrail on or off, your own system prompt text, input filter patterns and threshold, output scanner patterns, extra rules for the reviewer, and in the tools: ownership checks, the credit limit, and **confirmation for changes**. That last one holds every credit, address change or return until the customer's own next message confirms it, then the code itself makes exactly that change. Only what the customer types can confirm, never tool output, so it stops the poisoned review while genuine requests still go through. Files are parsed strictly, so a typo is an error rather than a silently missing defence.

`defend run` scores your version beside the tiers you name: attacks stopped against benign customers wrongly blocked, overall and by objective. `--out` saves results that `report` can chart.
