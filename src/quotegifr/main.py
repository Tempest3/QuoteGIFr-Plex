"""FastAPI application: app factory, lifespan (migrations + janitor) and base routes."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import contextlib
import logging
import shutil
import time
from urllib.parse import urlsplit

import httpx
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape
from starlette.middleware.sessions import SessionMiddleware

from . import __version__, auth, db, indexer, janitor, jobs, publish, subs, web
from .config import Settings
from .index import HL_CLOSE, HL_OPEN
from .plex import PlexClient
from .plextv import PLEX_TV, PlexTV

log = logging.getLogger("quotegifr")
PKG = Path(__file__).parent
EMBEDDED_BATCH = 10  # embedded extractions per sync pass (each reads a whole file)


def highlight(snippet: str) -> Markup:
    """Escape subtitle text, then turn FTS sentinels into <mark> tags."""
    safe = str(escape(snippet))
    return Markup(safe.replace(HL_OPEN, "<mark>").replace(HL_CLOSE, "</mark>"))


@functools.cache
def asset_version(name: str) -> str:
    """Short content hash of a static file. Appended as ?v=... so a new release changes the URL
    and Cloudflare and browsers can't keep serving an old stylesheet or script."""
    return hashlib.sha256((PKG / "static" / name).read_bytes()).hexdigest()[:10]


def fmt_ms(ms: int) -> str:
    s, ms = divmod(int(ms), 1000)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    return f"{h}:{m:02d}:{s:02d}.{ms // 100}" if h else f"{m}:{s:02d}.{ms // 100}"


def _publish_pending(settings: Settings, publisher: publish.R2Publisher) -> int:
    conn = db.connect(settings.db_path)
    try:
        return publish.retry_pending(conn, settings, publisher)
    finally:
        conn.close()


async def _janitor_loop(settings: Settings, conn, publisher: publish.R2Publisher | None = None) -> None:
    while True:
        if publisher:  # before pruning, so unpublished clips get a chance while still cached
            try:
                n = await asyncio.to_thread(_publish_pending, settings, publisher)
                if n:
                    log.info("published %d earlier clips to R2", n)
            except Exception:
                log.exception("R2 publish retry failed")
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


TRACK_CHECK_EVERY_S = 20 * 3600  # once a night, inside INDEX_WINDOW


def _track_check_due(conn) -> bool:
    last = indexer.get_kv(conn, "last_track_check") or {}
    return time.time() - last.get("at", 0) >= TRACK_CHECK_EVERY_S


def _sync_once(settings: Settings) -> None:
    """One background pass: Plex metadata sync, sidecar indexing, and (inside
    INDEX_WINDOW) a bounded batch of embedded-subtitle extraction."""
    conn = db.connect(settings.db_path)
    plex = PlexClient(settings.plex_url, settings.plex_token.get_secret_value(), settings.plex_timeout_s)
    try:
        st = indexer.sync_library(conn, plex, settings)
        if indexer.in_window(settings.index_window) and _track_check_due(conn):
            n = indexer.check_subtitle_tracks(conn, plex, settings)
            log.info("nightly subtitle track check: %d titles changed", n)
        ix = indexer.index_pending_plex(conn, plex, settings)
        if st.fetched or ix.indexed or ix.failed:
            log.info("sync: %d fetched, %d added, %d removed; indexed %d (%d failed) in %.0fs",
                     st.fetched, st.added, st.removed, ix.indexed, ix.failed, st.seconds + ix.seconds)
        if indexer.in_window(settings.index_window):
            ex = indexer.extract_embedded(conn, settings, limit=EMBEDDED_BATCH)
            if ex.indexed or ex.failed:
                log.info("embedded subtitles: indexed %d, failed %d", ex.indexed, ex.failed)
    finally:
        plex.close()
        conn.close()


async def _sync_loop(settings: Settings) -> None:
    await asyncio.sleep(5)
    while True:
        try:
            await asyncio.to_thread(_sync_once, settings)
        except Exception:
            log.exception("library sync failed")
        await asyncio.sleep(settings.sync_interval_min * 60)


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
        app.state.render_queue = jobs.RenderQueue(settings)
        plextv_http = httpx.Client(base_url=PLEX_TV, timeout=15)
        if not hasattr(app.state, "plextv_factory"):  # tests inject a fake
            device = f"QuoteGIFr ({urlsplit(settings.public_url).hostname or 'server'})"
            app.state.plextv_factory = lambda cid: PlexTV(cid, http=plextv_http, device_name=device)
        if not hasattr(app.state, "plex_as_user"):  # a Plex server client using a user's own token
            app.state.plex_as_user = lambda token: PlexClient(settings.plex_url, token, 30)
        if not hasattr(app.state, "server_info"):
            app.state.server_info = auth.ServerInfo(settings, app.state.plextv_factory(auth.client_id(conn)))
        app.state.rate_limiter = auth.RateLimiter()
        app.state.preview_sem = asyncio.Semaphore(1)  # frame grabs + quick previews, one at a time
        app.state.art_sem = asyncio.Semaphore(4)      # artwork fetches from Plex
        tasks = [asyncio.create_task(_janitor_loop(settings, conn, app.state.render_queue.publisher))]
        if settings.plex_url and settings.plex_token.get_secret_value() and settings.sync_interval_min > 0:
            tasks.append(asyncio.create_task(_sync_loop(settings)))
        else:
            log.warning("PLEX_URL/PLEX_TOKEN not set (or SYNC_INTERVAL_MIN=0): library sync disabled")
        try:
            yield
        finally:
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            plextv_http.close()
            if app.state.render_queue.publisher:
                app.state.render_queue.publisher.close()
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
    app.mount("/fonts", StaticFiles(directory=PKG / "fonts"), name="fonts")  # the caption font, for in-browser previews

    templates = Jinja2Templates(
        directory=PKG / "templates",
        context_processors=[lambda request: {"current_user": getattr(request.state, "user", None)}],
    )
    templates.env.filters["highlight"] = highlight
    templates.env.filters["ms"] = fmt_ms
    templates.env.filters["rows"] = subs.split_rows
    templates.env.globals["asset_version"] = asset_version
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

    app.include_router(auth.router)
    app.include_router(web.router)

    @app.exception_handler(auth.AuthRedirect)
    async def _auth_redirect(request: Request, exc: auth.AuthRedirect):
        return RedirectResponse(exc.url, 303)

    allowed_origins = {_origin(settings.public_url)}

    @app.middleware("http")
    async def _same_origin_writes(request: Request, call_next):
        """Reject state-changing requests from other sites (cookies are SameSite=Lax as well)."""
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if origin and origin != _origin(str(request.base_url)) and origin not in allowed_origins:
                return JSONResponse({"detail": "cross-site request refused"}, status_code=403)
        return await call_next(request)

    return app


def _origin(url: str) -> str:
    u = urlsplit(url)
    return f"{u.scheme}://{u.netloc}"


def app() -> FastAPI:  # uvicorn --factory quotegifr.main:app
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return create_app()
