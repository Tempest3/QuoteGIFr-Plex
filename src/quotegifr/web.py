"""HTTP routes: search, scope picker API, clip page, render API, public result pages."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from typing import Iterator

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from . import catalog, db, index, janitor, jobs
from .config import Settings

router = APIRouter()
PAGE = 50


# --- dependencies ------------------------------------------------------------

def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_db(settings: Settings = Depends(get_settings)) -> Iterator[sqlite3.Connection]:
    conn = db.connect(settings.db_path)
    try:
        yield conn
    finally:
        conn.close()


def require_user(settings: Settings = Depends(get_settings)) -> dict:
    """Placeholder until Plex login (milestone 6): only the LAN dev bypass is accepted."""
    if settings.dev_auth_bypass:
        return {"plex_id": None, "username": "dev"}
    raise HTTPException(503, "Sign-in is not implemented yet. Set DEV_AUTH_BYPASS=true on a trusted LAN only.")


def _templates(request: Request):
    return request.app.state.templates


def _opt_int(v: str | None) -> int | None:
    try:
        return int(v) if v not in (None, "") else None
    except ValueError:
        return None


# --- search ------------------------------------------------------------------

@router.get("/", response_class=HTMLResponse)
def search_page(
    request: Request,
    q: str = "",
    movie: str | None = None,
    show: str | None = None,
    season: str | None = None,
    episode: str | None = None,
    page: int = Query(1, ge=1, le=100),
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(require_user),
):
    scope = catalog.Scope(movie=_opt_int(movie), show=_opt_int(show), season=_opt_int(season),
                          episode=_opt_int(episode))
    if scope.movie:
        scope.show = scope.season = scope.episode = None
    if scope.episode and scope.season is None:
        scope.episode = None
    scope_info = catalog.describe_scope(conn, scope)
    if scope_info is None and not scope.is_empty():
        scope = catalog.Scope()  # stale/invalid keys: fall back to everything
    hits: list[index.Hit] = []
    q = q.strip()[:200]
    broad = bool(q) and scope.is_empty() and index.too_broad(q)
    if q and not broad:
        hits = index.search(conn, q, limit=PAGE + 1, offset=(page - 1) * PAGE, **scope.search_kwargs())
    more = len(hits) > PAGE
    return _templates(request).TemplateResponse(request, "search.html", {
        "q": q, "scope": scope, "scope_info": scope_info, "hits": hits[:PAGE], "page": page, "more": more,
        "broad": broad,
    })


@router.get("/api/titles")
def api_titles(q: str = Query("", max_length=100), conn=Depends(get_db), user=Depends(require_user)):
    q = q.strip()
    return {"results": catalog.find_titles(conn, q) if len(q) >= 2 else []}


@router.get("/api/shows/{show_key}/seasons")
def api_seasons(show_key: int, conn=Depends(get_db), user=Depends(require_user)):
    return {"seasons": catalog.seasons(conn, show_key)}


@router.get("/api/shows/{show_key}/seasons/{season}/episodes")
def api_episodes(show_key: int, season: int, conn=Depends(get_db), user=Depends(require_user)):
    return {"episodes": catalog.episodes(conn, show_key, season)}


# --- clip page -----------------------------------------------------------------

@router.get("/clip/{media_key}/{idx}", response_class=HTMLResponse)
def clip_page(request: Request, media_key: int, idx: int, conn=Depends(get_db), user=Depends(require_user),
              settings: Settings = Depends(get_settings)):
    m = catalog.media(conn, media_key)
    lines = index.context(conn, media_key, idx, before=6, after=6)
    if m is None or not any(ln.idx == idx for ln in lines):
        raise HTTPException(404, "line not found")
    return _templates(request).TemplateResponse(request, "clip.html", {
        "m": m, "label": catalog.label(m), "lines": lines, "idx": idx, "max_clip_ms": settings.max_clip_ms,
    })


# --- render API ----------------------------------------------------------------

class RenderIn(BaseModel):
    media_key: int
    start_idx: int
    end_idx: int
    pad_before_ms: int = Field(250, ge=0, le=3000)
    pad_after_ms: int = Field(400, ge=0, le=3000)
    burn_captions: bool = True
    fmt: str = Field("gif", pattern="^(gif|mp4|webp)$")
    width: int = 480
    fps: int = 12


@router.post("/api/renders")
async def api_create_render(body: RenderIn, request: Request, user=Depends(require_user)):
    settings: Settings = request.app.state.settings
    queue: jobs.RenderQueue = request.app.state.render_queue

    def prepare() -> str:
        conn = db.connect(settings.db_path)
        try:
            recipe = jobs.build_recipe(conn, jobs.ClipRequest(**body.model_dump()), settings.max_clip_ms)
            return jobs.create_render(conn, recipe, user.get("plex_id"))
        finally:
            conn.close()

    try:
        rid = await asyncio.to_thread(prepare)
        queue.submit(rid)
    except jobs.QueueFull as e:
        raise HTTPException(429, str(e))
    except ValueError as e:
        msg = e.errors()[0]["msg"] if hasattr(e, "errors") else str(e)
        raise HTTPException(422, msg.removeprefix("Value error, "))
    return JSONResponse({"id": rid, "url": f"/r/{rid}"}, status_code=202)


def _render_row(settings: Settings, rid: str) -> sqlite3.Row | None:
    if not (len(rid) == 32 and all(c in "0123456789abcdef" for c in rid)):
        return None
    conn = db.connect(settings.db_path)
    try:
        return conn.execute(
            "SELECT r.*, json_extract(r.recipe_json, '$.fmt') AS fmt, m.kind, m.title, m.year, m.show_title,"
            " m.season, m.episode FROM renders r LEFT JOIN media m ON m.rating_key = r.media_key WHERE r.id = ?",
            (rid,),
        ).fetchone()
    finally:
        conn.close()


async def _ensure_output(request: Request, row: sqlite3.Row) -> str:
    """Status after making sure a finished render's cached file exists (re-render if evicted)."""
    settings: Settings = request.app.state.settings
    status = row["status"]
    if status == "done" and not jobs.output_path(settings, row["id"], row["fmt"]).exists():
        try:
            request.app.state.render_queue.submit(row["id"])
            status = "queued"
        except jobs.QueueFull:
            status = "queued"
    elif status in ("queued", "running") and row["id"] not in request.app.state.render_queue._tasks:
        # Interrupted by a restart: run it again.
        request.app.state.render_queue.submit(row["id"])
    return status


@router.get("/api/renders/{rid}")
async def api_render_status(rid: str, request: Request):
    row = await asyncio.to_thread(_render_row, request.app.state.settings, rid)
    if row is None:
        raise HTTPException(404)
    status = await _ensure_output(request, row)
    out = {"id": rid, "status": status, "error": row["error"], "bytes": row["bytes"], "fmt": row["fmt"],
           "page": f"/r/{rid}"}
    if status == "done":
        out["file"] = f"/r/{rid}.{row['fmt']}"
    return out


# --- public results (shareable without login, per notes §9) --------------------
# The file route must come first: "/r/{rid}" would otherwise also match "abc.gif".

@router.get("/r/{rid}.{fmt}")
async def result_file(rid: str, fmt: str, request: Request):
    settings: Settings = request.app.state.settings
    row = await asyncio.to_thread(_render_row, settings, rid)
    if row is None or row["fmt"] != fmt:
        raise HTTPException(404)
    path = jobs.output_path(settings, rid, fmt)
    if not path.exists():
        await _ensure_output(request, row)
        try:
            await request.app.state.render_queue.wait(rid, settings.render_timeout_s + 10)
        except asyncio.TimeoutError:
            raise HTTPException(503, "still rendering, try again shortly")
        if not path.exists():
            raise HTTPException(410, "this clip can no longer be rendered")
    janitor.touch(path)
    return FileResponse(path, media_type=jobs.MEDIA_TYPES[fmt],
                        headers={"Cache-Control": "public, max-age=31536000, immutable"})


@router.get("/r/{rid}", response_class=HTMLResponse)
async def result_page(rid: str, request: Request):
    row = await asyncio.to_thread(_render_row, request.app.state.settings, rid)
    if row is None:
        raise HTTPException(404, "not found")
    status = await _ensure_output(request, row)
    label = catalog.label(row) if row["kind"] else "a title no longer in the library"
    recipe = json.loads(row["recipe_json"])
    quote = " ".join(c["text"].replace("\n", " ") for c in recipe.get("captions", []))
    return _templates(request).TemplateResponse(request, "result.html", {
        "r": row, "status": status, "label": label, "quote": quote,
        "file_url": f"/r/{rid}.{row['fmt']}", "public_url": request.app.state.settings.public_url.rstrip("/"),
    })
