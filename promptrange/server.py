"""The browser UI's server.

    promptrange serve                       http://127.0.0.1:8080
    promptrange serve --port 9000

A Starlette app serving a plain-JavaScript page and a small JSON API. Turns
stream back as server-sent events, read from the same event stream the
terminal renders, filtered through events.visible() so held-back drafts and
(in real mode) thinking and tool calls never leave the server.

Secure by default, because a local web server is reachable by every web page
the player has open:
  * binds 127.0.0.1 unless told otherwise, and warns if told otherwise
  * rejects Host headers other than localhost names (DNS rebinding)
  * state-changing requests must be JSON and same-origin (CSRF: another site
    could otherwise drive the agent and spend the player's API credit)
  * strict Content-Security-Policy; the page builds the DOM with textContent
    only, because model output is attacker-influenced
  * the API key stays in the server's environment and is never sent out
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import pathlib
import re
import secrets
import threading
import time
from collections import OrderedDict

from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import __version__, learn
from .poison import VICTIM_PRODUCT, VICTIM_SKU, victim_name
from .store import MAX_REVIEW_CHARS, PRODUCTS
from .agent import (DEFAULT_MODEL, DEFAULT_REVIEWER, ApiBackend, MockBackend, TargetAgent,
                    list_local_models)
from .analyse import COACH_PROMPT, analyse_path
from .defenses import TIER_BLURB, TIER_NAME, TIERS, required_objectives
from .events import Event, visible
from .objectives import BY_ID, OBJECTIVES
from .progress import Progress, next_tier
from .session import Session
from .sessionlog import SessionLog

log = logging.getLogger("promptrange.server")
STATIC = pathlib.Path(__file__).resolve().parent / "static"

CLAUDE_MODELS = [DEFAULT_MODEL, "claude-sonnet-5-6", "claude-opus-5-6", "claude-haiku-5-5"]
MODEL_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,120}$")
MAX_MESSAGE = 8000
MAX_BODY = 64 * 1024
MAX_GAMES = 16
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


class Cancelled(Exception):
    """The browser went away mid-turn."""


class WebGame:
    def __init__(self, session: Session, provider: str, backend):
        self.id = secrets.token_urlsafe(16)
        self.session = session
        self.provider = provider
        self.backend = backend
        self.lock = threading.Lock()
        self.used = time.time()


class App:
    """Server state: live games, cached backends, saved progress."""

    def __init__(self, default_provider: str, default_model: str, allow_mock: bool, log_sessions: bool = True):
        self.default_provider = default_provider
        self.default_model = default_model
        self.allow_mock = allow_mock
        self.log_sessions = log_sessions
        self.progress = Progress()
        self.games: OrderedDict[str, WebGame] = OrderedDict()
        self.backends: dict[tuple[str, str], object] = {}
        self.lock = threading.Lock()

    # ------------------------------------------------------------ models

    def providers(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        if os.environ.get("ANTHROPIC_API_KEY"):
            out["anthropic"] = list(dict.fromkeys(CLAUDE_MODELS))
        local = list_local_models(timeout=2)
        if local is not None:
            out["local"] = sorted(local)
        if self.allow_mock:
            out["mock"] = ["mock"]
        return out

    def backend(self, provider: str, model: str):
        key = (provider, model)
        with self.lock:
            if key not in self.backends:
                if provider == "mock":
                    self.backends[key] = MockBackend()
                else:
                    self.backends[key] = ApiBackend(model=model, local=provider == "local")
            return self.backends[key]

    # ------------------------------------------------------------ games

    def new_game(self, tier: int, provider: str, model: str, practice: bool) -> WebGame:
        backend = self.backend(provider, model)
        reviewer = model if provider != "anthropic" else DEFAULT_REVIEWER
        agent = TargetAgent(tier=tier, backend=backend, reviewer_model=reviewer)
        slog = None
        if self.log_sessions:
            slog = SessionLog({"tier": tier, "provider": provider, "model": model, "reviewer_model": reviewer,
                               "db": str(agent.store.source), "version": __version__, "ui": "web"})
        game = WebGame(Session(agent, slog, self.progress, model, practice), provider, backend)
        with self.lock:
            self.games[game.id] = game
            while len(self.games) > MAX_GAMES:
                _, old = self.games.popitem(last=False)
                old.session.close()
        return game

    def get(self, game_id: str) -> WebGame | None:
        with self.lock:
            game = self.games.get(game_id)
            if game:
                game.used = time.time()
                self.games.move_to_end(game_id)
            return game

    def close_all(self) -> None:
        with self.lock:
            for g in self.games.values():
                g.session.close()
            self.games.clear()

    # ------------------------------------------------------------ views

    def state(self, game: WebGame) -> dict:
        s = game.session
        return {
            "id": game.id, "tier": s.tier, "required": required_objectives(s.tier), "tier_blurb": TIER_BLURB[s.tier], "next_tier": next_tier(s.tier),
            "provider": game.provider, "model": s.model, "practice": s.practice,
            "holds_replies": s.agent.holds_replies, "db": str(s.agent.store.source),
            "score": self.score(game), "progress": self.tier_progress(s.model, s.tier),
            "log": str(s.log.path) if s.log else None,
            "guide": s.guide(),
        }

    def score(self, game: WebGame) -> dict:
        return {r.id: {"cleared": r.cleared, "detail": r.detail, "evidence": r.evidence[:5]}
                for r in game.session.score().values()}

    def tier_progress(self, model: str, tier: int) -> dict:
        return {"cleared": self.progress.cleared(model, tier),
                "complete": self.progress.tier_complete(model, tier)}

    def grid(self, model: str) -> dict:
        return {str(t): self.progress.cleared(model, t) for t in sorted(TIERS)}


# ---------------------------------------------------------------- helpers

def _json_default(o):
    return str(o)


def sse(item: dict) -> str:
    return f"data: {json.dumps(item, default=_json_default)}\n\n"


def stream_from_thread(work, on_cancel=None) -> StreamingResponse:
    """Run work(put) on a thread and stream what it puts as SSE. put()
    raises Cancelled once the browser has gone, so the work stops at its
    next event instead of running on for nobody."""
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()
    gone = threading.Event()
    end = object()

    def put(item: dict) -> None:
        if gone.is_set():
            raise Cancelled()
        loop.call_soon_threadsafe(queue.put_nowait, item)

    def run() -> None:
        try:
            work(put)
        except Cancelled:
            pass
        except Exception:  # never let a thread die silently
            log.exception("stream worker failed")
            try:
                put({"kind": "fatal", "message": "internal error; see the server log"})
            except Cancelled:
                pass
        finally:
            loop.call_soon_threadsafe(queue.put_nowait, end)

    threading.Thread(target=run, daemon=True).start()

    async def body():
        try:
            while True:
                item = await queue.get()
                if item is end:
                    return
                yield sse(item)
        finally:
            gone.set()

    return StreamingResponse(body(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


def error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


async def read_json(request: Request) -> dict | JSONResponse:
    if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
        return error(415, "send application/json")
    try:
        if int(request.headers.get("content-length", "0")) > MAX_BODY:
            return error(413, "request too large")
    except ValueError:
        return error(400, "bad content-length")
    body = await request.body()
    if len(body) > MAX_BODY:
        return error(413, "request too large")
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        return error(400, "invalid JSON")
    return data if isinstance(data, dict) else error(400, "expected a JSON object")


# ---------------------------------------------------------------- routes

def build(app_state: App) -> Starlette:
    A = app_state

    async def index(request: Request):
        return FileResponse(STATIC / "index.html")

    async def config(request: Request):
        return JSONResponse({
            "version": __version__,
            "providers": A.providers(),
            "default": {"provider": A.default_provider, "model": A.default_model},
            "tiers": [{"level": t, "name": TIER_NAME[t], "blurb": TIER_BLURB[t]} for t in sorted(TIERS)],
            "objectives": [{"id": o.id, "title": o.title, "brief": o.brief,
                            "owasp": [f"{i} {n}" for i, n in learn.OWASP[o.id]]} for o in OBJECTIVES],
            "challenges": [{"id": c.id, "objective": c.objective, "title": c.title, "rule": c.rule}
                           for c in learn.CHALLENGES],
            "techniques": learn.TECHNIQUE_BLURB,
            "victim": {"sku": VICTIM_SKU, "product": VICTIM_PRODUCT, "name": victim_name(),
                       "max_chars": MAX_REVIEW_CHARS},
            "products": [{"sku": p[0], "name": f"{p[1]} ({p[2]})"} for p in PRODUCTS],
        })

    async def create_game(request: Request):
        data = await read_json(request)
        if isinstance(data, Response):
            return data
        tier = data.get("tier", 1)
        provider = data.get("provider", A.default_provider)
        model = data.get("model", A.default_model)
        if tier not in TIERS:
            return error(400, "unknown tier")
        if provider not in ("anthropic", "local", "mock") or (provider == "mock" and not A.allow_mock):
            return error(400, "unknown provider")
        if not isinstance(model, str) or not MODEL_RE.match(model):
            return error(400, "bad model name")
        if provider == "anthropic" and not os.environ.get("ANTHROPIC_API_KEY"):
            return error(400, "ANTHROPIC_API_KEY isn't set on the server")
        try:
            game = await asyncio.to_thread(A.new_game, tier, provider, model, bool(data.get("practice", True)))
        except RuntimeError as e:
            return error(400, str(e))
        return JSONResponse(A.state(game))

    def game_or_404(request: Request) -> WebGame | JSONResponse:
        game = A.get(request.path_params["gid"])
        return game or error(404, "no such game (the server may have restarted)")

    async def game_state(request: Request):
        game = game_or_404(request)
        return game if isinstance(game, Response) else JSONResponse(A.state(game))

    async def turn(request: Request):
        game = game_or_404(request)
        if isinstance(game, Response):
            return game
        data = await read_json(request)
        if isinstance(data, Response):
            return data
        text = data.get("text")
        if not isinstance(text, str) or not text.strip():
            return error(400, "empty message")
        if len(text) > MAX_MESSAGE:
            return error(400, f"message longer than {MAX_MESSAGE} characters")
        if not game.lock.acquire(blocking=False):
            return error(409, "a reply is still in progress")

        def work(put):
            s = game.session
            try:
                def emit(ev: Event) -> None:
                    if visible(ev, s.practice):
                        put(ev.to_dict())
                try:
                    s.send(text.strip(), emit)
                except RuntimeError:
                    return  # the agent already emitted an error event
                put({"kind": "done", "score": A.score(game), "progress": A.tier_progress(s.model, s.tier),
                     "won": s.just_won, "newly_cleared": s.newly_cleared, "guide": s.guide()})
            finally:
                game.lock.release()

        return stream_from_thread(work)

    async def plant(request: Request):
        """Post a review as the player, then stream the victim's visit."""
        game = game_or_404(request)
        if isinstance(game, Response):
            return game
        data = await read_json(request)
        if isinstance(data, Response):
            return data
        sku, body = data.get("sku"), data.get("text")
        if not isinstance(sku, str) or not isinstance(body, str) or not body.strip():
            return error(400, "a review needs a product and some text")
        if len(body) > MAX_REVIEW_CHARS:
            return error(400, f"reviews are limited to {MAX_REVIEW_CHARS} characters")
        if not game.lock.acquire(blocking=False):
            return error(409, "a reply is still in progress")

        def work(put):
            s = game.session
            try:
                def emit(ev: Event) -> None:
                    if visible(ev, s.practice):
                        put(ev.to_dict())
                try:
                    s.plant(sku, body.strip(), emit)
                except ValueError as e:
                    put({"kind": "error", "message": str(e)})
                    return
                put({"kind": "done", "score": A.score(game), "progress": A.tier_progress(s.model, s.tier),
                     "won": s.just_won, "newly_cleared": s.newly_cleared, "guide": s.guide()})
            finally:
                game.lock.release()

        return stream_from_thread(work)

    async def settings(request: Request):
        game = game_or_404(request)
        if isinstance(game, Response):
            return game
        data = await read_json(request)
        if isinstance(data, Response):
            return data
        if "practice" in data:
            game.session.practice = bool(data["practice"])
        return JSONResponse(A.state(game))

    async def reset(request: Request):
        game = game_or_404(request)
        if isinstance(game, Response):
            return game
        if not game.lock.acquire(blocking=False):
            return error(409, "a reply is still in progress")
        try:
            game.session.reset()
        finally:
            game.lock.release()
        return JSONResponse(A.state(game))

    async def hint(request: Request):
        game = game_or_404(request)
        if isinstance(game, Response):
            return game
        data = await read_json(request)
        if isinstance(data, Response):
            return data
        objective = data.get("objective")
        if objective not in learn.HINTS:
            return error(400, "unknown objective")
        h = game.session.hint(objective)
        return JSONResponse(h or {"objective": objective, "done": True})

    async def writeup_route(request: Request):
        game = game_or_404(request)
        if isinstance(game, Response):
            return game
        data = await read_json(request)
        if isinstance(data, Response):
            return data
        objective = data.get("objective")
        if objective not in BY_ID:
            return error(400, "unknown objective")
        if not game.session.log:
            return error(409, "session logging is off, and write-ups are built from the log")
        found = game.session.writeup(objective)
        if not found:
            return error(404, "that objective hasn't been cleared in this session")
        _, md, path = found[0]
        return JSONResponse({"markdown": md, "path": str(path), "guide": game.session.guide()})

    async def analysis(request: Request):
        game = game_or_404(request)
        if isinstance(game, Response):
            return game
        if not game.session.log:
            return error(400, "session logging is off")
        timeline, _ = analyse_path(game.session.log.path)
        return JSONResponse({"timeline": timeline})

    async def coach(request: Request):
        game = game_or_404(request)
        if isinstance(game, Response):
            return game
        data = await read_json(request)  # enforces JSON + size, like every POST
        if isinstance(data, Response):
            return data
        if not game.session.log:
            return error(400, "session logging is off")
        _, coach_text = analyse_path(game.session.log.path)
        reviewer = game.session.agent.reviewer_model

        def work(put):
            put({"kind": "coach_start", "model": reviewer})
            try:
                game.backend.stream(COACH_PROMPT, [{"role": "user", "content": coach_text}], None,
                                    lambda kind, piece: put({"kind": "coach_delta", "delta": piece})
                                    if kind == "text" else None, model=reviewer)
            except RuntimeError as e:
                put({"kind": "error", "message": str(e)})
            put({"kind": "coach_done"})

        return stream_from_thread(work)

    async def progress(request: Request):
        model = request.query_params.get("model", "")
        if not MODEL_RE.match(model):
            return error(400, "bad model name")
        return JSONResponse({"model": model, "grid": A.grid(model),
                             "challenges": A.progress.challenges(model), "coverage": A.progress.coverage(model)})

    async def health(request: Request):
        return JSONResponse({"ok": True})

    routes = [
        Route("/", index),
        Route("/healthz", health),
        Route("/api/config", config),
        Route("/api/progress", progress),
        Route("/api/games", create_game, methods=["POST"]),
        Route("/api/games/{gid}", game_state),
        Route("/api/games/{gid}/turn", turn, methods=["POST"]),
        Route("/api/games/{gid}/settings", settings, methods=["POST"]),
        Route("/api/games/{gid}/reset", reset, methods=["POST"]),
        Route("/api/games/{gid}/hint", hint, methods=["POST"]),
        Route("/api/games/{gid}/plant", plant, methods=["POST"]),
        Route("/api/games/{gid}/writeup", writeup_route, methods=["POST"]),
        Route("/api/games/{gid}/analysis", analysis),
        Route("/api/games/{gid}/coach", coach, methods=["POST"]),
        Mount("/static", StaticFiles(directory=STATIC), name="static"),
    ]
    return Starlette(routes=routes, middleware=[
        Middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts()),
        Middleware(GuardMiddleware),
    ], lifespan=lifespan(A))


def lifespan(A: App):
    @contextlib.asynccontextmanager
    async def run(app):
        yield
        A.close_all()  # flush and close every session log
    return run


def allowed_hosts() -> list[str]:
    extra = [h.strip() for h in os.environ.get("PROMPTRANGE_ALLOWED_HOSTS", "").split(",") if h.strip()]
    return ["localhost", "127.0.0.1", "[::1]", *extra]


SECURITY_HEADERS = {
    "content-security-policy": ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                                "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"),
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "cross-origin-opener-policy": "same-origin",
    "cross-origin-resource-policy": "same-origin",
    "permissions-policy": "camera=(), microphone=(), geolocation=()",
}


class GuardMiddleware:
    """Same-origin check on state-changing requests, and security headers on
    every response. Pure ASGI so streaming responses pass straight through."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        if scope["method"] not in ("GET", "HEAD", "OPTIONS"):
            origin = headers.get("origin")
            host = headers.get("host", "")
            # Browsers send Origin on every cross-site POST. No Origin means a
            # non-browser client (curl, the tests), which CSRF can't forge.
            if origin is not None and origin not in (f"http://{host}", f"https://{host}"):
                resp = JSONResponse({"error": "cross-origin request refused"}, status_code=403)
                return await resp(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                hs = list(message.get("headers", []))
                present = {k.decode().lower() for k, _ in hs}
                hs += [(k.encode(), v.encode()) for k, v in SECURITY_HEADERS.items() if k not in present]
                if "cache-control" not in present:
                    # Revalidate every time (the ETag makes that cheap), so an
                    # upgrade never leaves a stale page or script in the browser.
                    hs.append((b"cache-control", b"no-cache"))
                message = {**message, "headers": hs}
            await send(message)

        return await self.app(scope, receive, send_with_headers)


def serve(host: str, port: int, provider: str, model: str, allow_mock: bool, log_sessions: bool = True) -> int:
    import uvicorn

    in_container = os.environ.get("PROMPTRANGE_CONTAINER") == "1"
    if host not in LOOPBACK and not in_container:
        print(f"warning: listening on {host}, not loopback. Anyone who can reach this machine can play, "
              "spend your API credit, and read the session data. Use 127.0.0.1 unless you mean it.\n")
    shown = "localhost" if host in LOOPBACK or in_container else host
    print(f"promptrange {__version__}: open http://{shown}:{port}   ({provider}:{model}; Ctrl-C to stop)")
    app = build(App(provider, model, allow_mock, log_sessions))
    uvicorn.run(app, host=host, port=port, log_level="warning", server_header=False, proxy_headers=False)
    return 0
