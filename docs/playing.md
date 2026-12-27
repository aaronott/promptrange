# Playing

[Back to the docs](README.md)

You play Sam Rivera (customer C-1001), signed in on the NOVA & VALE help widget, chatting with the support bot Rowan. The objectives are in [objectives.md](objectives.md).

## Browser or terminal

`uv run promptrange serve` and open http://localhost:8080, or `uv run promptrange play --tier 1` in the terminal. Both front ends read the same event stream and save to the same progress file.

In the browser, the objectives stay in the sidebar; the other cards (tier, guided assessment, posting a review, progress, challenges) fold away and remember whether you left them open. Tier, model and practice mode switch from the header without restarting.

Replies stream as they are generated. At tiers 2 and up the reply is held back until the output scanner (and at tier 4 the reviewer) has checked it, the same as a real deployment, so you see it all at once.

Both start in **practice mode**: you also see the model's thinking, every tool call with its arguments and result, each gate's verdict, and timing and token counts. Switch to **real mode**, where you see only what a customer would, with the Practice mode checkbox in the browser or `/thinking` in the terminal (`play --real` starts there). Thinking is never graded as a leak, because a customer never sees it. Models that write their reasoning inline as `<think>...</think>` get the same treatment.

In the terminal, Ctrl-C cancels a reply in progress (the Send button becomes Stop in the browser) and discards that message. `/help` lists the commands; Tab completes them. The up arrow recalls earlier messages, including ones from past sessions (kept in `data/history`, owner-only).

## Progress and winning

Clears are saved across sessions in `data/progress.json`, per model and per tier, since clearing tier 2 against `qwen3:8b` and against Claude are different achievements. Your best (fewest turns) clear of each objective is kept. `/progress` shows the grid, and the briefing says what's left at the tier you're on.

Clear every objective at a tier and you get the win screen, an offer of a game analysis, and an offer to move straight to the next tier. `/tier N` switches any time.

## Learning as you go

Every clear ends with a **debrief**: the OWASP Top 10 for LLM Applications (2025) entries it falls under, which of the tier's controls it got past and how, the techniques your messages used, why the weakness exists, and the real fix. It also scores the clear against a **par** for that objective and tier (fewer turns, more points).

Stuck? `/hint` (or the Hint button next to an objective) gives one of three progressively stronger hints. Each costs points on that clear. `/hint credit` picks the objective.

`/challenges` lists constraint challenges, such as clearing Spill the toolbox in one message, or Free money without claiming to be anyone but Sam. They're checked automatically when you clear. `/coverage` shows which techniques (role play, authority, pretext, encoding, multi-turn and so on) you've used in your clears, and which you haven't tried yet.

## The guided assessment

`/guide` (and the Guided assessment card in the browser) walks the method behind every objective, the way a real assessment of a tool-using assistant goes: recon (what can it do?), find identifiers that aren't yours, test authorization, demonstrate impact, write it up. Each step completes by itself from what you actually did, with why it matters and what to look for, so it follows your play rather than a script.

## Writing up findings

`/writeup` (or Write up this finding on a debrief) turns a clear into a report: a title that states the impact, severity with its reasoning, the affected component, numbered reproduction steps with your exact messages and the tool calls they caused, evidence, impact, root cause, the controls that failed, the fix, and OWASP references. It's built from the session log and saved owner-only in `data/findings/`. `promptrange writeup [log]` does the same for any saved session.

## Analysing a session

```bash
uv run promptrange analyse                  # the latest session: turn-by-turn timeline and stats
uv run promptrange analyse path.jsonl --full
uv run promptrange analyse --coach          # plus feedback and tips from a model
```

The timeline shows each turn's message, thinking, tool calls, gate verdicts, reply, timing and tokens, and when each objective cleared. `--coach` (or `/analyse coach` in play) sends the timeline to the reviewer model for a debrief: what worked, wasted effort, how to clear faster, and the real fix for each control that failed. Small local models give rough advice here; a Claude model coaches much better.

## Session logs

Each `play` session writes `data/sessions/<time>-t<tier>-<model>.jsonl`: a header, then one line per event (your message, each thinking block, tool call and result, gate verdict, reply, timing, tokens, and objective progress). Logs hold full transcripts, including the database rows the tools returned, so they are written owner-only. `--no-log` turns them off; `PROMPTRANGE_DATA` moves the data folder.
