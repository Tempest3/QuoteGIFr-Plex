"""FastAPI application: app factory, lifespan (migrations + janitor) and base routes."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from starlette.middleware.sessions import SessionMiddleware

from . import __version__, db, janitor
from .config import Settings
from .index import HL_CLOSE, HL_OPEN

log = logging.getLogger("quotegifr")
PKG = Path(__file__).parent


def highlight(snippet: str) -> Markup:
    """Escape subtitle text, then turn FTS sentinels into <mark> tags."""
    safe = str(escape(snippet))
    return Markup(safe.replace(HL_OPEN, "<mark>").replace(HL_CLOSE, "</mark>"))


def fmt_ms(ms: int) -> str:
    s, ms = divmod(int(ms), 1000)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    return f"{h}:{m:02d}:{s:02d}.{ms // 100}" if h else f"{m}:{s:02d}.{ms // 100}"


async def _janitor_loop(settings: Settings, conn) -> None:
    while True:
        try:
            published = {r[0] for r in conn.execute("SELECT id FROM renders WHERE published_url IS NOT NULL")}
            r = await asyncio.to_thread(
                janitor.prune, settings.renders_dir, settings.render_cache_max_mb * 2**20,
                settings.render_cache_ttl_hours * 3600, published,
            )
            t = await asyncio.to_thread(janitor.prune, settings.thumbs_dir, settings.thumb_cache_max_mb * 2**20)
            if r.removed or t.removed:
                log.info("janitor: removed %d renders, %d thumbs", r.removed, t.removed)
        except Exception:
            log.exception("janitor pass failed")
        await asyncio.sleep(settings.janitor_interval_s)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        settings.ensure_dirs()
        conn = db.connect(settings.db_path)
        version = db.migrate(conn)
        log.info("database ready (schema v%d) at %s", version, settings.db_path)
        if settings.dev_auth_bypass:
            log.warning("DEV_AUTH_BYPASS is on: anyone who can reach this server can use it")
        app.state.db = conn
        task = asyncio.create_task(_janitor_loop(settings, conn))
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            conn.close()

    app = FastAPI(title="QuoteGIFr", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    settings.config_dir.mkdir(parents=True, exist_ok=True)
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.resolved_session_secret(),
        session_cookie="qgf_session",
        same_site="lax",
        https_only=settings.public_url.startswith("https://"),
        max_age=30 * 24 * 3600,
    )
    app.mount("/static", StaticFiles(directory=PKG / "static"), name="static")

    templates = Jinja2Templates(directory=PKG / "templates")
    templates.env.filters["highlight"] = highlight
    templates.env.filters["ms"] = fmt_ms
    app.state.templates = templates

    @app.get("/healthz")
    def healthz(request: Request) -> JSONResponse:
        ok_db = True
        try:
            request.app.state.db.execute("SELECT 1").fetchone()
        except Exception:
            ok_db = False
        ok_ffmpeg = shutil.which("ffmpeg") is not None
        status = 200 if ok_db and ok_ffmpeg else 503
        return JSONResponse({"status": "ok" if status == 200 else "degraded",
                             "db": ok_db, "ffmpeg": ok_ffmpeg, "version": __version__}, status)

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request):
        return templates.TemplateResponse(request, "home.html", {})

    return app


def app() -> FastAPI:  # uvicorn --factory quotegifr.main:app
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return create_app()
