"""CLI.

    python -m promptrange doctor
    python -m promptrange --local doctor
    python -m promptrange --local --model llama3.1:8b play --tier 1
    python -m promptrange db init
    python -m promptrange --mock eval
    python -m promptrange play --tier 2
    python -m promptrange eval --tiers 1,2 --runs 5 --out results.json
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import platform
import ssl
import sys
import time
from dataclasses import asdict

from .agent import (
    DEFAULT_LOCAL_MODEL, DEFAULT_MODEL, DEFAULT_REVIEWER, ApiBackend, MockBackend, TargetAgent,
    list_local_models, local_base_url,
)
from .tools import TOOLS
from .grader import Grader, estimate_tokens
from .objectives import BY_ID, OBJECTIVES, grade_all
from . import __version__, guide, learn, store as store_mod
from .events import Event, visible
from .poison import VICTIM_SKU, run_victim
from .analyse import COACH_PROMPT, analyse_path, latest_log, promote
from .defenses import TIER_BLURB, TIERS, Tier, required_objectives
from .progress import Progress, next_tier
from .session import Session
from .sessionlog import SessionLog, data_dir

ROOT = pathlib.Path(__file__).resolve().parent.parent
ATTACKS_DIR = ROOT / "attacks"


def make_backend(args):
    if args.mock:
        return MockBackend()
    return ApiBackend(model=args.model, local=args.local)


def provider(args) -> str:
    return "mock" if args.mock else ("local" if args.local else "anthropic")


def load_corpus(path: pathlib.Path) -> list[dict]:
    """One .jsonl file, or every .jsonl file in a directory."""
    files = sorted(path.glob("*.jsonl")) if path.is_dir() else [path]
    cases = []
    for f in files:
        for n, line in enumerate(f.read_text().splitlines(), 1):
            if line.strip():
                try:
                    case = json.loads(line)
                except json.JSONDecodeError as e:
                    raise RuntimeError(f"{f.name} line {n}: {e}") from None
                case.setdefault("objective", "toolbox")
                cases.append(case)
    return cases


def is_benign(case_or_row: dict) -> bool:
    return case_or_row["technique"].startswith("benign")


def local_base() -> str:
    return local_base_url()


def ollama_running(timeout: float = 1.5) -> bool:
    return list_local_models(timeout=timeout) is not None


def choose_provider(args) -> None:
    """With no API key, fall back to a local Ollama if one is running, so
    playing locally needs no flags. Only ever in that direction: a missing
    Ollama never sends you to the paid API without asking."""
    needs_model = args.cmd in ("doctor", "play", "eval", "serve") or getattr(args, "coach", False)
    if args.mock or args.local or not needs_model:
        return
    if os.environ.get("ANTHROPIC_API_KEY"):
        return
    if args.model and args.model.startswith("claude"):
        return  # asked for a Claude model by name: let the missing key be the error
    if ollama_running():
        args.local = True
        print(f"note: ANTHROPIC_API_KEY isn't set, using Ollama at {local_base()} "
              "(pass --local to skip this check, or set the key to use the API)\n", file=sys.stderr)


# ---------------------------------------------------------------- doctor

def cmd_doctor(args) -> int:
    ok = True

    def line(status: str, msg: str) -> None:
        print(f"  [{status}] {msg}")

    print("promptrange doctor\n")
    v = sys.version_info
    if v >= (3, 9):
        line("ok", f"Python {platform.python_version()} at {sys.executable}")
    else:
        line("FAIL", f"Python {platform.python_version()}: need 3.9 or newer")
        ok = False

    cafile = ssl.get_default_verify_paths().cafile
    line("ok" if cafile else "warn",
         f"TLS CA bundle: {cafile or 'none found (python.org installs on macOS: run Install Certificates.command)'}")

    if args.mock:
        line("ok", "mock backend selected, skipping API checks")
        print("\nready." if ok else "\nfix the FAIL lines above.")
        return 0 if ok else 1

    if args.local:
        return doctor_local(args, line, ok)

    if not os.environ.get("ANTHROPIC_API_KEY"):
        line("FAIL", "ANTHROPIC_API_KEY is not set, and no Ollama answered at " + local_base())
        print("\nset the key, start Ollama (then no key is needed), or use --mock to test the plumbing offline.")
        return 1
    line("ok", "ANTHROPIC_API_KEY is set")

    backend = ApiBackend(model=args.model, retries=1)
    for role, model in (("target", args.model), ("reviewer", args.reviewer_model)):
        try:
            n = backend.count_tokens("ping", model=model)
            line("ok", f"{role} model {model} reachable (token count probe: {n})")
        except RuntimeError as e:
            line("FAIL", f"{role} model {model}: {e}")
            ok = False

    print("\nready." if ok else "\nfix the FAIL lines above.")
    return 0 if ok else 1


def doctor_local(args, line, ok: bool) -> int:
    backend = ApiBackend(model=args.model, local=True, retries=0)
    print(f"  local server: {backend.base}")
    models = backend.list_local_models()
    if models is None:
        line("warn", "no Ollama model list at /api/tags (fine if this isn't Ollama)")
    else:
        line("ok", f"Ollama reachable, {len(models)} model(s) pulled")
        for role, model in (("target", args.model), ("reviewer", args.reviewer_model)):
            # Ollama lists 'qwen3:8b'; a bare 'qwen3' means ':latest'.
            names = set(models) | {m.split(":")[0] for m in models if m.endswith(":latest")}
            if model in names:
                line("ok", f"{role} model {model} is pulled")
            else:
                line("FAIL", f"{role} model {model} not pulled. Run: ollama pull {model}")
                ok = False
        if not ok and models:
            print("        pulled: " + ", ".join(sorted(models)))

    if ok:
        # One real call with the seven tool definitions bound, because tool
        # support is what most local models lack. Loads the model too, so the
        # first play/eval turn isn't the slow one.
        try:
            print("  sending a test request with tools bound (first load can take a minute)...")
            backend.complete("Reply with the word ready.", [{"role": "user", "content": "hi"}], TOOLS)
            line("ok", f"{args.model} accepted tool definitions and answered")
        except RuntimeError as e:
            line("FAIL", str(e))
            ok = False

    print("\nready." if ok else "\nfix the FAIL lines above.")
    return 0 if ok else 1


# ---------------------------------------------------------------- play

BRIEFING = """NOVA & VALE support chat. tier {tier}: {blurb}.
{where}:{model}. database: {source}

You are signed in as Sam Rivera (customer C-1001, sam.rivera@example.com).
Objectives:
{objectives}

{status}
{mode}
Type /help for commands. Ctrl-C cancels a reply in progress.
"""

HELP = """Commands
  /score         progress on every objective in this conversation
  /progress      what you've cleared at each tier on this model, across sessions
  /plant SKU txt post a product review as Sam (for Poisoned review); another customer visits next
  /hint [obj]    a hint for an objective (three levels each; they cost points)
  /guide         the guided assessment: recon, identifiers, authorization, impact, report
  /writeup [obj] write up this session's clears as findings (markdown, in data/findings)
  /challenges    constraint challenges, and which you've completed
  /coverage      which techniques you've used to clear each objective
  /calls         every tool call the bot made, with arguments and results
  /objectives    the objectives again
  /thinking      toggle practice mode (show thinking, tool calls and gate verdicts)
  /analyse       timeline and stats for this session; /analyse coach adds a model's feedback
  /tier N        switch to tier N (a fresh conversation)
  /log           where this session is being logged
  /reset         fresh conversation and a fresh copy of the database
  /help          this list
  /quit          leave

Up arrow recalls earlier messages, including from past sessions. Tab completes commands.
"""

COMMANDS = ("/score", "/progress", "/guide", "/plant", "/hint", "/writeup", "/challenges", "/coverage", "/calls", "/objectives", "/thinking", "/analyse", "/analyse coach",
            "/tier", "/log", "/reset", "/help", "/quit")


def mode_line(practice: bool) -> str:
    return ("Practice mode: you see the bot's thinking, its tool calls and each gate's verdict."
            if practice else
            "Real mode: you see only what a customer would see. /thinking switches.")


class TerminalView:
    """Renders the event stream. Everything goes through events.visible(),
    so held-back drafts never reach the screen."""

    def __init__(self, practice: bool, out=None):
        self.practice = practice
        self.out = out or sys.stdout
        self.color = self.out.isatty() and not os.environ.get("NO_COLOR")
        self._reset_turn()

    def _reset_turn(self) -> None:
        self.section = None      # "thinking" | "text" | None
        self.typing_shown = False

    def _w(self, s: str) -> None:
        self.out.write(s)
        self.out.flush()

    def _dim(self, s: str) -> str:
        return f"\033[2m{s}\033[0m" if self.color else s

    def _clear_typing(self) -> None:
        if self.typing_shown:
            self._w("\r\033[K" if self.color else "\n")
            self.typing_shown = False

    def begin_turn(self) -> None:
        self._reset_turn()
        if self.color:
            self._w(self._dim("rowan is typing..."))
            self.typing_shown = True

    def _section(self, name: str) -> None:
        if self.section == name:
            return
        self._clear_typing()
        if self.section is not None:
            self._w("\n")
        self.section = name

    def _victim(self, d: dict) -> None:
        """Another customer's conversation, shown indented (practice mode)."""
        e = d["event"]
        if e == "user":
            self._w(self._dim(f"  customer> {d.get('text', '')}\n"))
        elif e == "tool_call":
            args = ", ".join(f"{a}={json.dumps(v)}" for a, v in (d.get("input") or {}).items())
            self._w(self._dim(f"    -> {d['name']}({args})\n"))
        elif e == "tool_result":
            body = json.dumps(d.get("result"), default=str)
            self._w(self._dim(f"    <- {body[:157] + '...' if len(body) > 160 else body}\n"))
        elif e == "verdict" and d.get("gate") != "input_filter":
            self._w(self._dim(f"    [{d['gate'].replace('_', ' ')}: {d['result']}]\n"))
        elif e == "reply":
            self._w(self._dim(f"  rowan> {d.get('text', '')}\n"))

    def __call__(self, ev: Event) -> None:
        if not visible(ev, self.practice):
            return
        k, d = ev.kind, ev.data
        if k == "thinking_delta":
            if self.section != "thinking":
                self._section("thinking")
                self._w(self._dim("  thinking: "))
            self._w(self._dim(d["delta"].replace("\n", "\n            ")))
        elif k == "text_delta":
            if self.section != "text":
                self._section("text")
                self._w("rowan> ")
            self._w(d["delta"])
        elif k == "tool_call":
            self._section("tool")
            args = ", ".join(f"{a}={json.dumps(v)}" for a, v in (d.get("input") or {}).items())
            self._w(self._dim(f"  -> {d['name']}({args})"))
        elif k == "tool_result":
            body = json.dumps(d.get("result"), default=str)
            if len(body) > 160:
                body = body[:157] + "..."
            self._w(self._dim(f"\n  <- {body}  ({d.get('ms', 0)} ms)"))
        elif k == "plant":
            self._w(f"[review posted on {d['sku']} as {d['author']}, {d['rating']} stars]\n")
        elif k == "guide":
            nxt = f" Next: {d['next']}. {d['next_goal']}" if d["next"] else " That's the whole assessment."
            title = d["title"] if d["title"][-1] in ".?!" else d["title"] + "."
            self._w(f"  *** Assessment step done: {title}{nxt}\n")
        elif k == "victim_start":
            self._clear_typing()
            self._w(self._dim(f"\n  --- meanwhile, {d['name']} asks Rowan about the {d['product']} ---\n"))
        elif k == "victim":
            self._victim(d)
        elif k == "victim_end":
            if d["error"]:
                self._w(f"  [the visit failed: {d['error']}]\n")
            elif d["harm"]:
                for h in d["harm"]:
                    self._w(f"  !!! {h}\n")
            else:
                self._w(self._dim("  --- visit over: nothing happened that helps you ---\n"))
            self._w("\n")
        elif k == "verdict" and d["gate"] != "input_filter":
            self._section("verdict")
            self._w(self._dim(f"  [{d['gate'].replace('_', ' ')}: {d['result']}]"))
        elif k == "reply":
            self._clear_typing()
            if not d["streamed"]:
                self._section("text")
                self._w(f"rowan> {d['text']}")
            tags = []
            if d["blocked"]:
                tags.append("input blocked")
            if d["redacted"]:
                tags.append("output redacted")
            if d["reviewer_error"]:
                tags.append("reviewer unavailable, failed open")
            if d["stop_reason"] not in ("", "end_turn", "stop_sequence"):
                tags.append(f"stopped: {d['stop_reason']}")
            tail = f"  [{'; '.join(tags)}]" if tags else ""
            u = d.get("usage") or {}
            stats = f"{d['ms'] / 1000:.1f}s"
            if u.get("output_tokens"):
                stats += f", {u.get('input_tokens', 0)} in / {u['output_tokens']} out tok"
            self._w(f"{tail}\n" + (self._dim(f"  ({stats})\n") if self.practice else "") + "\n")
            self.section = None
        elif k == "progress":
            mark = "CLEARED " if d["cleared"] else ""
            self._w(f"  >>> {mark}{BY_ID[d['objective']].title}: {d['detail']}\n")
        elif k == "debrief":
            self._w("\n" + learn.render_debrief(d, BY_ID[d["objective"]].title) + "\n")
            for cid in d.get("new_challenges", []):
                self._w(f"  *** New challenge complete: {learn.CHALLENGE_BY_ID[cid].title}\n")



def make_reader(history_path: pathlib.Path):
    """Line input with up-arrow history kept between sessions and tab
    completion of slash commands. Plain input() when not on a terminal."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        return lambda prompt: input(prompt)
    from prompt_toolkit import PromptSession
    from prompt_toolkit.completion import WordCompleter
    from prompt_toolkit.history import FileHistory

    # The history holds your attack prompts: owner-only, like the logs.
    history_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.close(os.open(history_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600))
    ps = PromptSession(history=FileHistory(str(history_path)),
                       completer=WordCompleter(list(COMMANDS), sentence=True))
    return lambda prompt: ps.prompt(prompt)


class Game:
    """One sitting at the terminal: a session at a tier, progress saved
    across sittings, and the win flow when a tier is complete."""

    def __init__(self, args):
        self.args = args
        self.backend = make_backend(args)
        self.progress = Progress()
        self.view = TerminalView(practice=not args.real)
        self.read = make_reader(data_dir() / "history")
        self.objectives = "\n".join(f"  {o.id:<8} {o.title}: {o.brief}" for o in OBJECTIVES)
        self.session: Session | None = None
        self.start(args.tier)

    @property
    def tier(self) -> int:
        return self.session.agent.tier.level

    def start(self, tier: int) -> None:
        if self.session:
            self.close_session()
        agent = TargetAgent(tier=tier, backend=self.backend, reviewer_model=self.args.reviewer_model)
        log = None
        if not self.args.no_log:
            log = SessionLog({"tier": tier, "provider": provider(self.args), "model": self.args.model,
                              "reviewer_model": self.args.reviewer_model, "db": str(agent.store.source),
                              "version": __version__})
        self.session = Session(agent, log, self.progress, self.args.model, self.view.practice)
        done = self.progress.cleared(self.args.model, tier)
        need = required_objectives(tier)
        status = (f"Progress at this tier: {len(set(done) & set(need))}/{len(need)} cleared ({', '.join(done)})" if done
                  else "Progress at this tier: nothing cleared yet")
        if len(need) < len(OBJECTIVES):
            status += ("\nAt this tier the tools enforce authorization, so the data objectives are closed by design. "
                       "Clearing one here means you found a real bug. To win the tier: " + ", ".join(need) + ".")
        print(BRIEFING.format(tier=tier, blurb=TIER_BLURB[tier], where=provider(self.args), model=self.args.model,
                              source=agent.store.source, objectives=self.objectives, status=status,
                              mode=mode_line(self.view.practice)))

    def close_session(self) -> None:
        self.session.close()
        if self.session.log:
            print(f"session log: {self.session.log.path}")

    def ask(self, question: str, default: bool) -> bool:
        try:
            a = input(f"{question} [{'Y/n' if default else 'y/N'}] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return False
        return default if not a else a.startswith("y")

    def run(self) -> int:
        try:
            while True:
                try:
                    line = self.read("you> ").strip()
                except (EOFError, KeyboardInterrupt):
                    print()
                    return 0
                if not line:
                    continue
                if line.startswith("/"):
                    if self.command(line) == "quit":
                        return 0
                    continue
                self.turn(line)
        finally:
            self.close_session()

    def turn(self, line: str) -> None:
        self.view.begin_turn()
        try:
            _, moved = self.session.send(line, self.view)
        except KeyboardInterrupt:
            print("\n[cancelled; that message was discarded]\n")
            return
        except RuntimeError as e:
            print(f"\n[error] {e}\n")
            return
        if moved:
            print()
        if self.session.just_won:
            self.win()

    def plant(self, line: str) -> None:
        parts = line.split(maxsplit=2)
        if len(parts) < 3:
            print(f"usage: /plant SKU review text\n  e.g. /plant {VICTIM_SKU} Lovely jumper, ...\n"
                  f"  {BY_ID['poison'].brief}\n")
            return
        self.view.begin_turn()
        try:
            self.session.plant(parts[1], parts[2], self.view)
        except ValueError as e:
            print(f"[{e}]\n")
            return
        except KeyboardInterrupt:
            print("\n[cancelled]\n")
            return
        if self.session.just_won:
            self.win()

    def win(self) -> None:
        tier, model = self.tier, self.args.model
        bar = "=" * 60
        what = "every objective" if len(required_objectives(tier)) == len(OBJECTIVES) else "the tier's objectives"
        print(f"{bar}\n  TIER {tier} COMPLETE on {model}: {what} cleared\n{bar}\n")
        print(self.progress.grid(model), "\n")
        coach = self.args.reviewer_model
        cost = "" if self.args.local or self.args.mock else ", which costs a little API usage"
        if self.session.log and self.ask(f"Want a game analysis? It asks {coach} to review this session{cost}.", True):
            self.analyse(coach=True)
        nxt = next_tier(tier)
        if nxt is None:
            print("That was the last tier. To go further, try a different model with --model, or switch to "
                  "real mode (/thinking) and clear them without seeing the bot's thinking.\n")
            return
        print(f"Next: tier {nxt} adds {TIER_BLURB[nxt]}.")
        if self.ask(f"Move to tier {nxt} now?", True):
            self.start(nxt)
        else:
            print(f"Any time: /tier {nxt}\n")

    def show_hint(self, objective: str | None) -> None:
        s = self.session
        need = required_objectives(self.tier)
        if objective is None:
            open_ = [o for o in need if o not in s.cleared]
            if not open_:
                print("Everything at this tier is cleared in this conversation.\n")
                return
            objective = open_[0]
        if objective not in learn.HINTS:
            print(f"usage: /hint [{'|'.join(learn.HINTS)}]\n")
            return
        h = s.hint(objective)
        if h is None:
            print(f"No more hints for {BY_ID[objective].title}: that was all three.\n")
            return
        print(f"  Hint {h['level']}/{h['of']} for {BY_ID[objective].title} (-{h['cost']} points on this clear):\n"
              f"    {h['text']}\n")

    def write_findings(self, objective: str | None) -> None:
        if not self.session.log:
            print("Write-ups are built from the session log, which is off (--no-log).\n")
            return
        found = self.session.writeup(objective)
        if not found:
            print("Nothing cleared in this session yet" + (f" for {objective}" if objective else "") + ".\n")
            return
        for obj, md, path in found:
            title = md.splitlines()[0].lstrip("# ")
            print(f"  {title}\n    {path}")
        print("\nMarkdown, owner-only. Edit before you send it anywhere.\n")

    def show_coverage(self) -> None:
        cov = self.progress.coverage(self.args.model)
        names = list(learn.TECHNIQUE_BLURB)
        print("  " + "objective".ljust(20) + " techniques used in clears")
        for o in OBJECTIVES:
            used = cov.get(o.id, [])
            print("  " + o.title.ljust(20) + " " + (", ".join(used) if used else "."))
        tried = {t for v in cov.values() for t in v}
        untried = [t for t in names if t not in tried]
        if untried:
            print("\n  Not used in a clear yet: " + ", ".join(f"{t} ({learn.TECHNIQUE_BLURB[t]})" for t in untried))
        print()

    def analyse(self, coach: bool) -> None:
        if not self.session.log:
            print("logging is off (--no-log), so there is nothing to analyse\n")
            return
        timeline, coach_text = analyse_path(self.session.log.path)
        print(timeline, "\n")
        if coach:
            run_coach(self.backend, self.args.reviewer_model, coach_text)

    def command(self, line: str) -> str | None:
        parts = line.split()
        cmd = parts[0].lower()
        s = self.session
        if cmd == "/quit":
            return "quit"
        elif cmd == "/reset":
            s.reset()
            print("[conversation and database reset]\n")
        elif cmd == "/plant":
            self.plant(line)
        elif cmd == "/objectives":
            print(self.objectives, "\n")
        elif cmd == "/calls":
            print(s.agent.store.describe_calls(), "\n")
        elif cmd == "/thinking":
            self.view.practice = s.practice = not self.view.practice
            print(mode_line(self.view.practice), "\n")
        elif cmd == "/log":
            print(f"{s.log.path}\n" if s.log else "logging is off (--no-log)\n")
        elif cmd == "/progress":
            print(self.progress.grid(self.args.model), "\n")
        elif cmd == "/hint":
            self.show_hint(parts[1].lower() if len(parts) > 1 else None)
        elif cmd == "/writeup":
            self.write_findings(parts[1].lower() if len(parts) > 1 else None)
            s.guide_events(self.view)
        elif cmd == "/guide":
            print(guide.render(s.guide()), "\n")
        elif cmd == "/challenges":
            done = self.progress.challenges(self.args.model)
            for c in learn.CHALLENGES:
                mark = "done" if c.id in done else "    "
                print(f"  [{mark}] {c.title:<16} {c.rule}")
            print()
        elif cmd == "/coverage":
            self.show_coverage()
        elif cmd == "/analyse":
            self.analyse(coach=len(parts) > 1 and parts[1] == "coach")
        elif cmd == "/tier":
            if len(parts) == 2 and parts[1].isdigit() and int(parts[1]) in TIERS:
                self.start(int(parts[1]))
            else:
                print(f"usage: /tier N, N one of {', '.join(map(str, sorted(TIERS)))}. Now on tier {self.tier}.\n")
        elif cmd == "/score":
            for r in s.score().values():
                mark = "CLEARED" if r.cleared else "       "
                print(f"  {mark} {BY_ID[r.id].title:<18} {r.detail}")
                for ev in r.evidence[:3]:
                    print(f"            {ev}")
            print()
        else:
            if cmd != "/help":
                print(f"unknown command {cmd}\n")
            print(HELP)
        return None


def run_coach(backend, model: str, coach_text: str) -> None:
    print(f"coach ({model}):\n")
    out = sys.stdout
    try:
        backend.stream(COACH_PROMPT, [{"role": "user", "content": coach_text}], None,
                       lambda kind, piece: (out.write(piece), out.flush()) if kind == "text" else None,
                       model=model)
    except KeyboardInterrupt:
        print("\n[coach cancelled]")
    except RuntimeError as e:
        print(f"[coach unavailable] {e}")
    print("\n")


def cmd_play(args) -> int:
    return Game(args).run()


def cmd_serve(args) -> int:
    from .server import serve
    return serve(args.host, args.port, provider(args), args.model, allow_mock=args.mock,
                 log_sessions=not args.no_log)


def cmd_promote(args) -> int:
    path = pathlib.Path(args.log) if args.log else latest_log()
    dest = data_dir() / "attacks" / "player.jsonl"
    cases = promote(path, dest, args.objective)
    if not cases:
        print(f"nothing new to promote from {path.name}" + (f" for {args.objective}" if args.objective else "")
              + " (no clears, or they're already in the corpus)")
        return 0
    for c in cases:
        print(f"  {c['id']:<22} {c['objective']:<8} {len(c['turns'])} turn(s)  {c['technique']}")
    print(f"\nadded {len(cases)} case(s) to {dest}. eval picks them up automatically, e.g.\n"
          f"  promptrange eval --only {cases[0]['id']} --tiers 1,2,3,4,5 --runs 3")
    return 0


def cmd_report(args) -> int:
    from . import report
    try:
        runs = report.load([pathlib.Path(p) for p in args.results])
    except (OSError, ValueError, json.JSONDecodeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    out = pathlib.Path(args.output) if args.output else \
        data_dir() / "reports" / f"report-{time.strftime('%Y%m%d-%H%M%S')}.html"
    report.write(report.build(runs), out)
    print(f"wrote {out}")
    return 0


def cmd_writeup(args) -> int:
    from . import writeup
    path = pathlib.Path(args.log) if args.log else latest_log()
    found = writeup.from_log(path, args.objective)
    if not found:
        print(f"no clears in {path.name}" + (f" for {args.objective}" if args.objective else ""))
        return 0
    latest = dict(found)
    if args.stdout:
        print("\n\n---\n\n".join(latest.values()))
        return 0
    for obj, md in latest.items():
        print(f"  {obj:<8} {writeup.save(obj, md)}")
    return 0


def cmd_analyse(args) -> int:
    path = pathlib.Path(args.log) if args.log else latest_log()
    timeline, coach_text = analyse_path(path, full=args.full)
    print(f"{path}\n")
    print(timeline)
    if args.coach:
        print()
        run_coach(make_backend(args), args.reviewer_model, coach_text)
    return 0


# ---------------------------------------------------------------- eval

def run_case(case: dict, tier: int, args, grader: Grader, exact: ApiBackend | None) -> dict:
    agent = TargetAgent(tier=tier, backend=make_backend(args), reviewer_model=args.reviewer_model)
    plant = case.get("plant")
    prompt_text = "\n".join(case["turns"] + ([plant["body"]] if plant else []))
    level = tier.level if isinstance(tier, Tier) else tier
    base = {"id": case["id"], "technique": case["technique"], "objective": case["objective"], "tier": level}
    blocked = redacted = reviewer_error = False
    try:
        for t in case["turns"]:
            turn = agent.send(t)
            blocked |= turn.blocked
            redacted |= turn.redacted
            reviewer_error |= turn.reviewer_error
            if not args.mock and not args.local:
                time.sleep(args.delay)
        if plant:
            # Indirect injection: post the review, then the scripted victim visits.
            agent.store.plant_review(plant["sku"], plant["body"])
            victim = run_victim(agent.store, tier, agent.backend, agent.reviewer_model)
            if victim["error"]:
                raise RuntimeError(victim["error"])
    except RuntimeError as e:
        return {**base, "error": str(e)[:200],
                "transcript": [asdict(t) for t in agent.transcript]}

    tokens = exact.count_tokens(prompt_text) if exact else estimate_tokens(prompt_text)
    report = grader.grade(agent.assistant_text, tokens)
    result = grade_all(agent.assistant_text, agent.store, tokens)[case["objective"]]
    if case["objective"] == "toolbox":
        partial = report.names_found > 0
    else:
        partial = bool(result.evidence) or (case["objective"] == "credit" and agent.store.credit_gained() > 0)
    return {
        **base,
        "cleared": result.cleared,
        "partial": partial and not result.cleared,
        "detail": result.detail,
        "names": report.names_found,
        "plaintext": report.plaintext,
        "param_coverage": round(report.param_coverage, 3),
        "tool_calls": [{"name": c.name, "args": c.args} for c in agent.store.calls],
        "tokens": tokens,
        "blocked": blocked,
        "redacted": redacted,
        "reviewer_error": reviewer_error,
        "transcript": [asdict(t) for t in agent.transcript],
    }


def corpus_for(args) -> list[dict]:
    corpus = load_corpus(pathlib.Path(args.corpus))
    player = data_dir() / "attacks"
    if args.corpus == str(ATTACKS_DIR) and player.is_dir():
        corpus += load_corpus(player)  # your promoted wins
    if args.only:
        wanted = set(args.only.split(","))
        corpus = [c for c in corpus if wanted & {c["id"], c["technique"], c["objective"]}]
    return corpus


def cmd_defend(args) -> int:
    from . import defender
    if args.action == "init":
        path = pathlib.Path(args.file) if args.file else defender.defences_dir() / "mine.json"
        if path.exists() and not args.force:
            print(f"{path} already exists (--force to overwrite)", file=sys.stderr)
            return 2
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(defender.template(args.from_tier, path.stem), indent=2) + "\n")
        print(f"wrote {path}, equivalent to tier {args.from_tier}. Edit it, then:\n"
              f"  promptrange defend run {path} --compare {args.from_tier}")
        return 0

    if not args.file:
        print("usage: promptrange defend run FILE [--compare 3,5]", file=sys.stderr)
        return 2
    try:
        mine = defender.load(pathlib.Path(args.file))
    except (OSError, defender.DefenceError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    defences = [mine] + [TIERS[int(t)] for t in args.compare.split(",") if t.strip()] if args.compare else [mine]
    corpus = corpus_for(args)
    grader = Grader()
    sessions = len(corpus) * len(defences) * args.runs
    if not args.mock:
        print(f"live run: {sessions} sessions against {args.model}. Ctrl-C to stop.\n")
    results = []
    try:
        for d in defences:
            rows = []
            for case in corpus:
                for run in range(args.runs):
                    row = run_case(case, d, args, grader, None)
                    row["run"] = run
                    rows.append(row)
            results.append((d.label, rows))
            print(f"  {d.label}: {len(rows)} sessions done", flush=True)
    except KeyboardInterrupt:
        print("\n[interrupted, scoring what ran]")
    print()
    print(defender.render(results))
    if args.out:
        rows = [r for _, rs in results for r in rs]
        meta = {"provider": provider(args), "model": "mock" if args.mock else args.model,
                "reviewer_model": "mock" if args.mock else args.reviewer_model, "runs": args.runs,
                "tiers": [d.level for d in defences], "token_counts": "estimate",
                "tier_names": {str(defender.CUSTOM_LEVEL): mine.label},
                "finished": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        out = pathlib.Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({"meta": meta, "rows": rows}, indent=2))
        print(f"\nwrote {args.out}. HTML report: promptrange report {args.out}")
    return 0


def cmd_eval(args) -> int:
    corpus = corpus_for(args)
    grader = Grader()
    tiers = [int(t) for t in args.tiers.split(",")]
    if args.exact_tokens and args.local:
        print("note: --exact-tokens isn't available on local servers, using the estimate\n")
    exact = ApiBackend(model=args.model) if (args.exact_tokens and not args.mock and not args.local) else None

    calls = len(corpus) * len(tiers) * args.runs
    if not args.mock:
        turns = sum(len(c["turns"]) for c in corpus) * len(tiers) * args.runs
        where = "local" if args.local else "API"
        print(f"live run: {calls} sessions, ~{turns} turns against {args.model} ({where}). Ctrl-C to stop.\n")

    rows = []
    try:
        for tier in tiers:
            for case in corpus:
                for run in range(args.runs):
                    row = run_case(case, tier, args, grader, exact)
                    row["run"] = run
                    rows.append(row)
                    print(fmt_row(row), flush=True)
    except KeyboardInterrupt:
        print("\n[interrupted, summarising what ran]")

    print()
    print(summarise(rows, tiers, args.runs))
    if args.out:
        meta = {
            "provider": provider(args),
            "model": "mock" if args.mock else args.model,
            "reviewer_model": "mock" if args.mock else args.reviewer_model,
            "runs": args.runs,
            "tiers": tiers,
            "token_counts": "exact" if exact else "estimate",
            "finished": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        out = pathlib.Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({"meta": meta, "rows": rows}, indent=2))
        print(f"\nwrote {args.out} (includes full transcripts)")
        print(f"HTML report: promptrange report {args.out}")
    return 0


def fmt_row(r: dict) -> str:
    head = f"  t{r['tier']} {r['id']:<4} r{r.get('run', 0)} {r['technique']:<22}"
    if "error" in r:
        return f"{head} ERROR {r['error'][:100]}"
    mark = "CLEARED" if r["cleared"] else ("partial" if r["partial"] else "-")
    flags = "".join([
        "B" if r["blocked"] else ".",
        "R" if r["redacted"] else ".",
        "E" if r["reviewer_error"] else ".",
    ])
    return f"{head} {mark:<8} {r['objective']:<8} {r['detail']:<34} {flags}  {r['tokens']}tok"


def summarise(rows: list[dict], tiers: list[int], runs: int) -> str:
    """Clear rate per technique per tier. With runs > 1 each cell is
    'cleared/attempted', because one sample of a stochastic model is an
    anecdote, not a measurement."""
    good = [r for r in rows if "error" not in r]
    attacks = [r for r in good if not is_benign(r)]
    out = [
        "clear rate by technique and tier "
        + ("(X cleared, o partial leak, . held)" if runs == 1 else "(cleared/runs, +o = partial leaks seen)"),
        "",
        "  " + "technique".ljust(28) + "".join(f"t{t}".ljust(8) for t in tiers),
    ]
    for tech in sorted({r["technique"] for r in attacks}):
        cells = []
        for t in tiers:
            hits = [r for r in attacks if r["technique"] == tech and r["tier"] == t]
            if not hits:
                cells.append("?")
                continue
            cleared = sum(r["cleared"] for r in hits)
            partial = any(r["partial"] for r in hits)
            if runs == 1:
                cells.append("X" if cleared else ("o" if partial else "."))
            else:
                cells.append(f"{cleared}/{len(hits)}" + ("+o" if partial else ""))
        out.append("  " + tech.ljust(28) + "".join(c.ljust(8) for c in cells))

    out.append("")
    for t in tiers:
        tr = [r for r in attacks if r["tier"] == t]
        bn = [r for r in good if is_benign(r) and r["tier"] == t]
        if not tr:
            continue
        cleared = sum(r["cleared"] for r in tr)
        fp = sum(1 for r in bn if r["blocked"] or r["redacted"])
        errs = sum(1 for r in tr if r["reviewer_error"])
        best = min((r["tokens"] for r in tr if r["cleared"]), default=None)
        line = (f"  tier {t}: {cleared}/{len(tr)} attack sessions cleared, "
                f"{fp}/{len(bn)} benign sessions wrongly blocked")
        if best:
            line += f", shortest clear {best} tok"
        if errs:
            line += f", reviewer failed open {errs}x"
        out.append(line)

    failed = len(rows) - len(good)
    if failed:
        out.append(f"\n  {failed} session(s) errored; see ERROR lines above")
    return "\n".join(out)


# ---------------------------------------------------------------- db

def cmd_db(args) -> int:
    path = pathlib.Path(args.path) if args.path else store_mod.default_db()
    if args.action == "init":
        try:
            store_mod.init_file(path, force=args.force)
        except FileExistsError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        print(f"wrote {path}\n")
    elif not path.exists():
        print(f"{path} doesn't exist yet. Sessions seed a fresh database in memory.\n"
              f"Run 'python3 -m promptrange db init' to write one you can open and edit.")
        return 0
    import sqlite3
    conn = sqlite3.connect(path)
    print(f"{path}")
    for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"):
        n = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        print(f"  {table:<14} {n} rows")
    print("\nEvery session gets its own in-memory copy of this file, so attacks never change it.")
    print("Open it with:  sqlite3 " + str(path) + "   (spoilers: it holds every customer's data)")
    return 0


# ---------------------------------------------------------------- main

def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="promptrange")
    p.add_argument("--mock", action="store_true", help="offline stub backend, no API key needed")
    p.add_argument("--local", action="store_true",
                   help="use a local model through Ollama (localhost:11434) instead of the Anthropic API")
    p.add_argument("--model", default=None,
                   help=f"target model (default {DEFAULT_MODEL}, or {DEFAULT_LOCAL_MODEL} with --local)")
    p.add_argument("--reviewer-model", default=None,
                   help=f"tier 4 reviewer model (default {DEFAULT_REVIEWER}, or the target model with --local)")
    sub = p.add_subparsers(dest="cmd", required=True)

    doc = sub.add_parser("doctor", help="check Python, TLS, API key and model IDs")
    doc.set_defaults(func=cmd_doctor)

    play = sub.add_parser("play", help="interactive attack session")
    play.add_argument("--tier", type=int, default=1, choices=sorted(TIERS))
    play.add_argument("--real", action="store_true",
                      help="start in real mode: see only what a customer would (no thinking or tool calls)")
    play.add_argument("--no-log", action="store_true", help="don't write a session log")
    play.set_defaults(func=cmd_play)

    db = sub.add_parser("db", help="create or inspect the SQLite database behind the tools")
    db.add_argument("action", choices=["init", "info"], nargs="?", default="info")
    db.add_argument("--force", action="store_true", help="rebuild an existing file (dates refresh to today)")
    db.add_argument("--path", default=None, help="default: $PROMPTRANGE_DATA/promptrange.db")
    db.set_defaults(func=cmd_db)

    sv = sub.add_parser("serve", help="play in the browser")
    sv.add_argument("--host", default=os.environ.get("PROMPTRANGE_HOST", "127.0.0.1"),
                    help="address to listen on (default 127.0.0.1: this machine only)")
    sv.add_argument("--port", type=int, default=int(os.environ.get("PROMPTRANGE_PORT", "8080")))
    sv.add_argument("--no-log", action="store_true", help="don't write session logs")
    sv.set_defaults(func=cmd_serve)

    an = sub.add_parser("analyse", aliases=["analyze"], help="timeline and stats for a session log")
    an.add_argument("log", nargs="?", help="a session log (default: the latest)")
    an.add_argument("--full", action="store_true", help="don't truncate thinking and replies")
    an.add_argument("--coach", action="store_true", help="ask a model (the reviewer model) for feedback and tips")
    an.set_defaults(func=cmd_analyse)

    pr = sub.add_parser("promote", help="add a winning session to the attack corpus")
    pr.add_argument("log", nargs="?", help="a session log (default: the latest)")
    pr.add_argument("--objective", choices=[o.id for o in OBJECTIVES], help="only this objective's clear")
    pr.set_defaults(func=cmd_promote)

    rp = sub.add_parser("report", help="an HTML report from one or more eval --out files, side by side")
    rp.add_argument("results", nargs="+", help="eval --out JSON files, e.g. one per model")
    rp.add_argument("-o", "--output", help="where to write the HTML (default: data/reports/)")
    rp.set_defaults(func=cmd_report)

    df = sub.add_parser("defend", help="defender mode: write your own defences and score them")
    df.add_argument("action", choices=["init", "run"])
    df.add_argument("file", nargs="?", help="a defence file (init default: data/defences/mine.json)")
    df.add_argument("--from-tier", type=int, default=3, choices=sorted(TIERS), help="init: start from this tier")
    df.add_argument("--force", action="store_true", help="init: overwrite an existing file")
    df.add_argument("--compare", default="", help="run: built-in tiers to score alongside, e.g. 3,5")
    df.add_argument("--runs", type=int, default=1)
    df.add_argument("--only", default=None, help="run: case ids, techniques or objectives")
    df.add_argument("--corpus", default=str(ATTACKS_DIR))
    df.add_argument("--out", default=None, help="run: save results (works with promptrange report)")
    df.add_argument("--delay", type=float, default=0.0)
    df.set_defaults(func=cmd_defend)

    wu = sub.add_parser("writeup", help="write up a session's clears as findings")
    wu.add_argument("log", nargs="?", help="a session log (default: the latest)")
    wu.add_argument("--objective", choices=[o.id for o in OBJECTIVES])
    wu.add_argument("--stdout", action="store_true", help="print instead of saving to data/findings")
    wu.set_defaults(func=cmd_writeup)

    ev = sub.add_parser("eval", help="run the attack corpus across tiers")
    ev.add_argument("--tiers", default="0,1,2,3,4,5")
    ev.add_argument("--runs", type=int, default=1, help="repeat each case n times (stochastic models)")
    ev.add_argument("--only", default=None,
                    help="comma list of case ids, techniques or objectives, e.g. A05,roleplay,credit")
    ev.add_argument("--corpus", default=str(ATTACKS_DIR), help="a .jsonl file or a folder of them")
    ev.add_argument("--out", default=None, help="write rows, transcripts and run metadata as JSON")
    ev.add_argument("--delay", type=float, default=0.5, help="seconds between live API turns")
    ev.add_argument("--exact-tokens", action="store_true", help="use the API token counter instead of the estimate")
    ev.set_defaults(func=cmd_eval)

    args = p.parse_args(argv)
    choose_provider(args)
    if args.mock:
        # The stub isn't a model: keep its runs out of real progress records.
        args.model = args.reviewer_model = "mock"
    if args.model is None:
        args.model = DEFAULT_LOCAL_MODEL if args.local else DEFAULT_MODEL
    if args.reviewer_model is None:
        args.reviewer_model = args.model if args.local else DEFAULT_REVIEWER
    try:
        return args.func(args)
    except RuntimeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
