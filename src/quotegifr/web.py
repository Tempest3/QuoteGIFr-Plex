"""HTTP routes: search, scope picker API, clip page, render API, public result pages."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import shutil
import sqlite3
import subprocess
from typing import Iterator

import httpx
from fastapi import APIRouter, Depends, Form, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from . import access, catalog, db, index, indexer, janitor, jobs, publish, render, subs
from .auth import check_render_quota, limit_interactive, require_admin, require_user
from .config import Settings
from .deps import get_db, get_settings
from .plex import PlexClient

log = logging.getLogger("quotegifr")

router = APIRouter()
PAGE = 50


# --- dependencies ------------------------------------------------------------

def _templates(request: Request):
    return request.app.state.templates


def _visible_media(conn: sqlite3.Connection, user: dict, media_key: int) -> None:
    """404 unless this user may see the title (the same answer as for a key that doesn't exist)."""
    if not access.for_user(user).can_see_media(conn, media_key):
        raise HTTPException(404, "title not found")


def _visible_media_in_thread(settings: Settings, user: dict, media_key: int) -> None:
    conn = db.connect(settings.db_path)
    try:
        _visible_media(conn, user, media_key)
    finally:
        conn.close()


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
    tab: str | None = Query(None, pattern="^(movies|shows)$"),
    full: bool = False,
    reread: str = Query("", pattern=r"^(\d+,\d+,\d+,\d+|unreachable)?$"),
    conn: sqlite3.Connection = Depends(get_db),
    user: dict = Depends(require_user),
):
    scope = catalog.Scope(movie=_opt_int(movie), show=_opt_int(show), season=_opt_int(season),
                          episode=_opt_int(episode))
    if scope.movie:
        scope.show = scope.season = scope.episode = None
    if scope.episode and scope.season is None:
        scope.episode = None
    acc = access.for_user(user)
    hidden = ((scope.movie and not acc.can_see_media(conn, scope.movie))
              or (scope.show and not acc.can_see_show(conn, scope.show)))
    scope_info = None if hidden else catalog.describe_scope(conn, scope)
    lost_title = scope_info is None and not scope.is_empty()
    if lost_title:
        scope = catalog.Scope()  # stale/invalid (or not shared) keys: fall back to everything
    hits: list[index.Hit] = []
    q = q.strip()[:200]
    # Quotes are always searched inside a chosen movie or show; a quote with no title (an old link) is dropped.
    no_title = bool(q) and scope.is_empty() and not lost_title
    if scope.is_empty():
        q = ""
    if q:
        hits = index.search(conn, q, limit=PAGE + 1, offset=(page - 1) * PAGE, access=acc, prefix=True,
                            **scope.search_kwargs())
    more = len(hits) > PAGE
    # Only offer Movies / TV shows if this user has something there; open on one they do have.
    tabs = catalog.browse_tabs(conn, acc)
    if tab not in tabs:
        tab = tabs[0] if tabs else None
    browse = None if q else _browse(conn, scope, tab, full, acc)
    return _templates(request).TemplateResponse(request, "search.html", {
        "q": q, "scope": scope, "scope_info": scope_info, "hits": hits[:PAGE], "page": page, "more": more,
        "browse": browse, "tab": tab, "tabs": tabs, "no_title": no_title,
        "lost_title": lost_title,
        "reread": _reread_result(reread) if user.get("is_admin") else None,
        "first_visit": conn.execute("SELECT 1 FROM renders WHERE user_id IS ? LIMIT 1", (user.get("plex_id"),)).fetchone() is None,
    })


def _reread_result(value: str) -> dict | None:
    if not value:
        return None
    if value == "unreachable":
        return {"unreachable": True}
    return dict(zip(("indexed", "failed", "lines", "missing"), map(int, value.split(","))))


@router.post("/admin/reread")
def admin_reread(request: Request, movie: str = Form(""), show: str = Form(""), season: str = Form(""),
                 episode: str = Form(""), admin: dict = Depends(require_admin), conn=Depends(get_db),
                 settings: Settings = Depends(get_settings)):
    """Read a title's subtitles from Plex again (e.g. after the file was replaced under the same name)."""
    scope = catalog.Scope(movie=_opt_int(movie), show=_opt_int(show), season=_opt_int(season),
                          episode=_opt_int(episode))
    if scope.media_key:
        keys = [scope.media_key]
        back = f"/?movie={scope.movie}" if scope.movie else f"/?show={scope.show}&season={scope.season}&episode={scope.episode}"
    elif scope.show:
        sql, args = "SELECT rating_key FROM media WHERE show_key = ?", [scope.show]
        if scope.season is not None:
            sql, args = sql + " AND season = ?", args + [scope.season]
        keys = [r[0] for r in conn.execute(sql, args)]
        back = f"/?show={scope.show}" + (f"&season={scope.season}" if scope.season is not None else "")
    else:
        raise HTTPException(422, "pick a movie or show")
    if not settings.plex_url:
        raise HTTPException(404, "Plex isn't set up")
    if not keys:  # removed by a sync since the page was opened: the page says so
        return RedirectResponse(back, 303)
    plex = PlexClient(settings.plex_url, settings.plex_token.get_secret_value(), settings.plex_timeout_s)
    try:
        st = indexer.reread_subtitles(conn, plex, settings, keys)
    except httpx.HTTPError:
        # Said on the page, not with a 502: Cloudflare replaces those with an error page of its own.
        log.warning("couldn't re-read subtitles from Plex", exc_info=True)
        return RedirectResponse(f"{back}&reread=unreachable", 303)
    finally:
        plex.close()
    log.info("admin %s: re-read subtitles for %d titles (%d indexed, %d failed, %d no longer in Plex)",
             admin.get("username"), len(keys), st.indexed, st.failed, st.missing)
    return RedirectResponse(f"{back}&reread={st.indexed},{st.failed},{st.lines},{st.missing}", 303)


TRANSCRIPT_LINES = 400
PREVIEW_TIMEOUT_S = 45  # 320px previews normally take ~1 s; anything near this means a bad file


def _browse(conn: sqlite3.Connection, scope: catalog.Scope, tab: str | None, full: bool,
            acc: access.Access = access.EVERYTHING) -> dict:
    """What to show under the search box when nothing has been searched yet."""
    if scope.media_key:
        m = catalog.media(conn, scope.media_key)
        total = conn.execute("SELECT COUNT(*) FROM sub_lines WHERE media_key = ?", (scope.media_key,)).fetchone()[0]
        n = total if full else TRANSCRIPT_LINES
        return {"kind": "transcript", "media": m, "lines": index.context(conn, scope.media_key, 0, 0, n - 1),
                "total": total, "art": m["rating_key"], "still": m["kind"] == "episode"}
    if scope.show and scope.season is not None:
        return {"kind": "episodes", "entries": catalog.episodes(conn, scope.show, scope.season)}
    if scope.show:
        return {"kind": "seasons", "entries": catalog.season_grid(conn, scope.show), "show": scope.show}
    if tab is None:
        return {"kind": "none"}
    # The home page has both grids: the title filter searches movies and shows together.
    return {"kind": "titles", "groups": [
        {"kind": t, "entries": catalog.movies_grid(conn, acc) if t == "movies" else catalog.shows_grid(conn, acc)}
        for t in catalog.browse_tabs(conn, acc)]}


ART_SIZES = {"poster": (200, 300), "still": (400, 225)}


@router.get("/art/{key}/{size}.jpg")
async def artwork(key: int, size: str, request: Request, user=Depends(require_user)):
    """Plex artwork resized by Plex, cached on the cache drive. The Plex token never reaches browsers."""
    settings: Settings = request.app.state.settings
    if size not in ART_SIZES:
        raise HTTPException(404)
    out = settings.thumbs_dir / "art" / f"{key}-{size}.jpg"
    if out.exists() and not access.for_user(user).unrestricted:
        def known() -> bool:
            conn = db.connect(settings.db_path)
            try:
                return catalog.artwork_key_known(conn, key, access.for_user(user))
            finally:
                conn.close()
        if not await asyncio.to_thread(known):
            raise HTTPException(404)
    if not out.exists():
        def fetch() -> bytes | None:
            conn = db.connect(settings.db_path)
            try:
                if not catalog.artwork_key_known(conn, key, access.for_user(user)):
                    return None
            finally:
                conn.close()
            plex = PlexClient(settings.plex_url, settings.plex_token.get_secret_value(), 20)
            try:
                return plex.photo(key, *ART_SIZES[size])
            finally:
                plex.close()
        async with request.app.state.art_sem:
            if not out.exists():
                try:
                    data = await asyncio.to_thread(fetch)
                except (httpx.HTTPError, ValueError):
                    raise HTTPException(404, "no artwork")
                if data is None:
                    raise HTTPException(404)
                out.parent.mkdir(parents=True, exist_ok=True)
                tmp = out.with_suffix(".part")
                tmp.write_bytes(data)
                tmp.replace(out)
    janitor.touch(out)
    return FileResponse(out, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=604800"})


@router.get("/api/titles")
def api_titles(q: str = Query("", max_length=100), conn=Depends(get_db), user=Depends(require_user)):
    q = q.strip()
    return {"results": catalog.find_titles(conn, q, access=access.for_user(user)) if len(q) >= 2 else []}


@router.get("/api/shows/{show_key}/seasons")
def api_seasons(show_key: int, conn=Depends(get_db), user=Depends(require_user)):
    if not access.for_user(user).can_see_show(conn, show_key):
        raise HTTPException(404, "show not found")
    return {"seasons": catalog.seasons(conn, show_key)}


@router.get("/api/shows/{show_key}/seasons/{season}/episodes")
def api_episodes(show_key: int, season: int, conn=Depends(get_db), user=Depends(require_user)):
    if not access.for_user(user).can_see_show(conn, show_key):
        raise HTTPException(404, "show not found")
    return {"episodes": catalog.episodes(conn, show_key, season)}


# --- clip editor (scrubber) ------------------------------------------------------

CONTEXT_LINES = 6


def _reopen_lines(conn, media_key: int, r: dict, idx: int) -> tuple[list, bool]:
    """The subtitle lines a saved clip was made from, and whether they had to be found again by time.

    A clip stores line numbers, but the subtitle may have been re-read since (a replaced or re-timed file), and
    then those numbers point at other lines. Each caption also keeps its line's times, so if those no longer
    match, take the lines that now sit at the same place in the video.
    """
    sel = r.get("source_lines") or [idx, idx]
    lines = index.context(conn, media_key, sel[0], 0, sel[1] - sel[0])
    now = {ln.idx: (ln.start_ms, ln.end_ms) for ln in lines}
    caps = [c for c in r.get("captions", []) if c.get("idx") is not None]
    if (len(lines) == sel[1] - sel[0] + 1
            and all(now.get(c["idx"]) == (c["start_ms"], c["end_ms"]) for c in caps)):
        return lines, False
    # The span the old lines covered. Blanked lines left no caption and so no times: then widen it to the trim.
    lo = min((c["start_ms"] for c in caps), default=r["start_ms"])
    hi = max((c["end_ms"] for c in caps), default=r["end_ms"])
    if len(caps) < sel[1] - sel[0] + 1:
        lo, hi = min(lo, r["start_ms"]), max(hi, r["end_ms"])
    found = index.lines_between(conn, media_key, lo, hi)
    # Drop lines that only graze the span: keep those with at least half their own length inside it.
    inside = [ln for ln in found if 2 * (min(ln.end_ms, hi) - max(ln.start_ms, lo)) >= ln.end_ms - ln.start_ms]
    found = inside or found
    if not found:  # nothing at that time any more: the line nearest the clip's start
        row = conn.execute("SELECT idx FROM sub_lines WHERE media_key = ? ORDER BY ABS(start_ms - ?) LIMIT 1",
                           (media_key, r["start_ms"])).fetchone()
        found = index.context(conn, media_key, row["idx"], 0, 0) if row else []
    return found[:41], True


@router.get("/clip/{media_key}/{idx}", response_class=HTMLResponse)
def clip_page(request: Request, media_key: int, idx: int, end: int | None = None, src: str | None = Query(None, alias="from"),
              conn=Depends(get_db), user=Depends(require_user), settings: Settings = Depends(get_settings)):
    m = catalog.media(conn, media_key)
    if m is None:
        raise HTTPException(404, "title not found")
    _visible_media(conn, user, media_key)
    init: dict = {"start_idx": idx, "end_idx": idx}
    if src:  # reopen a previous render with its selection, trim, captions and options
        row = conn.execute("SELECT recipe_json FROM renders WHERE id = ? AND media_key = ?", (src, media_key)).fetchone()
        if row:
            r = json.loads(row["recipe_json"])
            lines_sel, moved = _reopen_lines(conn, media_key, r, idx)
            sel = [lines_sel[0].idx, lines_sel[-1].idx] if lines_sel else [idx, idx]
            last_rows = len(subs.split_rows(lines_sel[-1].text)) - 1 if lines_sel else 0
            rows = [0, None] if moved else (r.get("source_rows") or [0, None])
            rows = [rows[0], last_rows if rows[1] is None else rows[1]]
            overrides = {}
            if not moved:  # rewritten captions belong to the old lines; after a re-read, start from the new text
                by_idx = {c.get("idx"): c["text"] for c in r.get("captions", [])}
                for i, ln in enumerate(lines_sel):
                    text = by_idx.get(ln.idx, "")  # a missing selected line was blanked
                    if text != jobs.selected_text(ln.text, i == 0, i == len(lines_sel) - 1, *rows)[:200]:
                        overrides[str(ln.idx)] = text
            init = {
                "start_idx": sel[0], "end_idx": sel[1], "start_row": rows[0], "end_row": rows[1],
                "in_ms": r["start_ms"], "out_ms": r["end_ms"],
                "fmt": r["fmt"], "width": r["width"], "fps": r["fps"], "burn_captions": r["burn_captions"],
                "caption_size": r.get("caption_size", "m"), "captions": overrides,
            }
            if lines_sel and not (lines_sel[0].start_ms - jobs.TRIM_WINDOW_MS <= r["start_ms"]
                                  and r["end_ms"] <= lines_sel[-1].end_ms + jobs.TRIM_WINDOW_MS):
                init["in_ms"] = init["out_ms"] = None  # the old trim is too far from the lines now; start afresh
    elif end is not None and idx <= end <= idx + 40:
        init["end_idx"] = end
    lines = index.context(conn, media_key, init["start_idx"], CONTEXT_LINES,
                          init["end_idx"] - init["start_idx"] + CONTEXT_LINES)
    if not any(ln.idx == init["start_idx"] for ln in lines):
        raise HTTPException(404, "line not found")
    return _templates(request).TemplateResponse(request, "clip.html", {
        "m": m, "label": catalog.label(m), "lines": lines, "init": init,
        "max_clip_ms": settings.max_clip_ms, "trim_window_ms": jobs.TRIM_WINDOW_MS,
    })


@router.get("/api/media/{media_key}/lines")
def api_lines(media_key: int, start: int = Query(ge=0), end: int = Query(ge=0),
              conn=Depends(get_db), user=Depends(require_user)):
    if end < start or end - start > 60:
        raise HTTPException(422, "ask for at most 60 lines")
    _visible_media(conn, user, media_key)
    lines = index.context(conn, media_key, start, 0, end - start)
    return {"lines": [{"idx": ln.idx, "start_ms": ln.start_ms, "end_ms": ln.end_ms, "text": ln.text,
                       "rows": subs.split_rows(ln.text)} for ln in lines]}


FRAME_WIDTHS = (320, 640)
STRIP_MAX_FRAMES = 120  # 30 s at one frame per 250 ms: the trim window around a full 10 s selection fits
_video_notes: dict[tuple[int, int | None], str | None] = {}  # (media_key, file_size) -> warning


@router.get("/api/media/{media_key}/video-notes")
async def api_video_notes(media_key: int, request: Request, user=Depends(require_user)):
    """Known problems with this title's video that the editor should mention (e.g. Dolby Vision profile 5)."""
    settings: Settings = request.app.state.settings

    def lookup():
        conn = db.connect(settings.db_path)
        try:
            _visible_media(conn, user, media_key)
            return jobs.resolve_source(conn, settings, media_key)
        finally:
            conn.close()
    try:
        m, src = await asyncio.to_thread(lookup)
    except FileNotFoundError:
        return {"warning": None}  # the page already says the title can't be clipped
    key = (media_key, m["file_size"])
    if key not in _video_notes:
        try:
            info = await asyncio.to_thread(render.probe, src)
        except (render.RenderError, OSError, subprocess.TimeoutExpired):
            return {"warning": None}  # not cached: try again next time
        if len(_video_notes) > 1000:
            _video_notes.clear()
        _video_notes[key] = render.colour_warning(info)
    return {"warning": _video_notes[key]}


@router.get("/api/media/{media_key}/strip")
async def api_strip(media_key: int, request: Request, start: int = Query(ge=0), n: int = Query(ge=1, le=STRIP_MAX_FRAMES),
                    user=Depends(require_user)):
    """Filmstrip for the trimmer: n small frames from `start`, one every 250 ms, in one JPEG. Cached."""
    settings: Settings = request.app.state.settings
    if start % render.STRIP_STEP_MS:
        raise HTTPException(422, f"start must be a multiple of {render.STRIP_STEP_MS} ms")
    await asyncio.to_thread(_visible_media_in_thread, settings, user, media_key)
    out = settings.thumbs_dir / str(media_key) / f"strip_{start}_{n}_{render.STRIP_WIDTH}{render.LOOK}.jpg"
    if not out.exists():
        limit_interactive(request, user)
        def lookup():
            conn = db.connect(settings.db_path)
            try:
                return jobs.resolve_source(conn, settings, media_key)
            finally:
                conn.close()
        try:
            m, src = await asyncio.to_thread(lookup)
        except FileNotFoundError as e:
            raise HTTPException(404, str(e))
        if m["duration_ms"] and start >= m["duration_ms"]:
            raise HTTPException(422, "past the end of the video")
        out.parent.mkdir(parents=True, exist_ok=True)
        async with request.app.state.preview_sem:
            if await request.is_disconnected():
                raise HTTPException(499, "client went away")
            if not out.exists():
                try:
                    await render.filmstrip(src, start, n, out, accel=request.app.state.render_queue.accel)
                except render.RenderError as e:
                    raise HTTPException(500, str(e)[:300])
    janitor.touch(out)
    return FileResponse(out, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@router.get("/api/media/{media_key}/frame")
async def api_frame(media_key: int, request: Request, t: int = Query(ge=0), w: int = 320, user=Depends(require_user)):
    """One exact frame as JPEG for the trim handles. Cached; generation is serialized to bound CPU."""
    settings: Settings = request.app.state.settings
    if w not in FRAME_WIDTHS:
        raise HTTPException(422, f"w must be one of {FRAME_WIDTHS}")
    t = round(t / 10) * 10
    await asyncio.to_thread(_visible_media_in_thread, settings, user, media_key)
    out = settings.thumbs_dir / str(media_key) / f"{t}_{w}{render.LOOK}.jpg"
    if not out.exists():
        limit_interactive(request, user)
        def lookup():
            conn = db.connect(settings.db_path)
            try:
                return jobs.resolve_source(conn, settings, media_key)
            finally:
                conn.close()
        try:
            m, src = await asyncio.to_thread(lookup)
        except FileNotFoundError as e:
            raise HTTPException(404, str(e))
        if m["duration_ms"] and t > m["duration_ms"]:
            raise HTTPException(422, "past the end of the video")
        out.parent.mkdir(parents=True, exist_ok=True)
        async with request.app.state.preview_sem:
            if await request.is_disconnected():  # the user moved on while this waited its turn
                raise HTTPException(499, "client went away")
            if not out.exists():
                try:
                    await render.thumbnail(src, t, w, out, accel=request.app.state.render_queue.accel)
                except render.RenderError as e:
                    raise HTTPException(500, str(e)[:300])
    janitor.touch(out)
    return FileResponse(out, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


# --- render API ----------------------------------------------------------------

class RenderIn(BaseModel):
    media_key: int
    start_idx: int
    end_idx: int
    pad_before_ms: int = Field(250, ge=0, le=3000)
    pad_after_ms: int = Field(400, ge=0, le=3000)
    start_row: int = Field(0, ge=0, le=20)
    end_row: int | None = Field(None, ge=0, le=20)
    start_ms: int | None = Field(None, ge=0)
    end_ms: int | None = Field(None, ge=0)
    captions: dict[int, str] | None = None
    burn_captions: bool = True
    caption_size: str = Field("m", pattern="^[sml]$")
    fmt: str = Field("gif", pattern="^(gif|mp4|webp)$")
    width: int = 480
    fps: int = 12


def _http_error(e: Exception) -> HTTPException:
    if isinstance(e, jobs.QueueFull):
        return HTTPException(429, str(e))
    msg = e.errors()[0]["msg"] if hasattr(e, "errors") else str(e)
    return HTTPException(422, msg.removeprefix("Value error, "))


@router.post("/api/renders")
async def api_create_render(body: RenderIn, request: Request, user=Depends(require_user)):
    settings: Settings = request.app.state.settings
    queue: jobs.RenderQueue = request.app.state.render_queue

    def prepare() -> str:
        conn = db.connect(settings.db_path)
        try:
            _visible_media(conn, user, body.media_key)
            check_render_quota(conn, settings, user)
            recipe = jobs.build_recipe(conn, jobs.ClipRequest(**body.model_dump()), settings.max_clip_ms)
            return jobs.create_render(conn, recipe, user.get("plex_id"))
        finally:
            conn.close()

    try:
        rid = await asyncio.to_thread(prepare)
        queue.submit(rid)
    except (jobs.QueueFull, ValueError) as e:
        raise _http_error(e)
    return JSONResponse({"id": rid, "url": f"/r/{rid}"}, status_code=202)


@router.post("/api/previews")
async def api_preview(body: RenderIn, request: Request, user=Depends(require_user)):
    """Small, fast MP4 of the current selection. Not stored as a render; cached by recipe hash."""
    settings: Settings = request.app.state.settings
    limit_interactive(request, user)
    spec = body.model_copy(update={"fmt": "mp4", "width": 320, "fps": 12})

    def prepare():
        conn = db.connect(settings.db_path)
        try:
            _visible_media(conn, user, spec.media_key)
            recipe = jobs.build_recipe(conn, jobs.ClipRequest(**spec.model_dump()), settings.max_clip_ms)
            _, src = jobs.resolve_source(conn, settings, recipe.media_key)
            return recipe, src
        finally:
            conn.close()

    try:
        recipe, src = await asyncio.to_thread(prepare)
    except (ValueError, FileNotFoundError) as e:
        raise _http_error(e)
    key = hashlib.sha1((render.LOOK + recipe.model_dump_json(exclude={"source_lines", "source_rows"})).encode()).hexdigest()[:20]
    out = settings.thumbs_dir / "previews" / f"{key}.mp4"
    if not out.exists():
        async with request.app.state.preview_sem:
            if await request.is_disconnected():
                raise HTTPException(499, "client went away")
            if not out.exists():
                try:
                    await render.render_clip(src, recipe, out, settings.tmp_dir / f"p-{key}", settings.fonts_dir,
                                             max_clip_ms=settings.max_clip_ms,
                                             timeout_s=min(settings.render_timeout_s, PREVIEW_TIMEOUT_S),
                                             accel=request.app.state.render_queue.accel)
                except (render.RenderError, ValueError) as e:
                    raise HTTPException(500, str(e)[:300])
                finally:
                    shutil.rmtree(settings.tmp_dir / f"p-{key}", ignore_errors=True)
    return {"url": f"/p/{key}.mp4", "start_ms": recipe.start_ms, "end_ms": recipe.end_ms}


@router.get("/p/{key}.mp4")
def preview_file(key: str, request: Request, user=Depends(require_user)):
    if not (len(key) == 20 and all(c in "0123456789abcdef" for c in key)):
        raise HTTPException(404)
    path = request.app.state.settings.thumbs_dir / "previews" / f"{key}.mp4"
    if not path.exists():
        raise HTTPException(404)
    janitor.touch(path)
    return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "private, max-age=3600"})


def _valid_rid(rid: str) -> bool:
    return len(rid) == 32 and all(c in "0123456789abcdef" for c in rid)


def _render_row(settings: Settings, rid: str) -> sqlite3.Row | None:
    if not _valid_rid(rid):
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
    if status == "done" and row["published_url"]:
        return status  # lives on R2; the local copy is only a cache
    cached = jobs.output_path(settings, row["id"], row["fmt"]).exists()
    if status == "done" and cached and row["r2_evicted_at"]:
        request.app.state.render_queue.republish(row["id"])  # evicted from R2 to make room: put it back
    if status == "done" and not cached:  # evicted locally (and from R2, if it was there): re-render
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
    if status == "done":  # "file" is what the share page shows: its loads aren't counted as hits
        out["file"] = (row["published_url"] or f"/r/{rid}.{row['fmt']}") + "?from=page"
        out["link"] = _file_link(request, row)
    return out


def _file_link(request: Request, row: sqlite3.Row) -> str:
    """The address to paste into chats: the R2 copy if published, else this server's file URL."""
    return row["published_url"] or (
        request.app.state.settings.public_url.rstrip("/") + f"/r/{row['id']}.{row['fmt']}")


# --- public results (shareable without login, per notes §9) --------------------
# The file route must come first: "/r/{rid}" would otherwise also match "abc.gif".

def _download_name(rid: str, fmt: str) -> str:
    return f"quotegifr-{rid[:8]}.{fmt}"


def _hit(settings: Settings, rid: str) -> bool:
    conn = db.connect(settings.db_path)
    try:
        return publish.record_hit(conn, rid)
    finally:
        conn.close()


@router.post("/api/hits/{rid}", status_code=204)
async def api_hit(rid: str, request: Request, x_hit_key: str = Header("")):
    """View count from the Cloudflare Worker in front of the R2 bucket (it serves those files itself)."""
    key = request.app.state.settings.hit_key.get_secret_value()
    if not key or not hmac.compare_digest(x_hit_key.encode(), key.encode()):
        raise HTTPException(403)
    if not _valid_rid(rid) or not await asyncio.to_thread(_hit, request.app.state.settings, rid):
        raise HTTPException(404)
    return Response(status_code=204)


@router.get("/r/{rid}.{fmt}")
async def result_file(rid: str, fmt: str, request: Request, download: bool = False,
                      from_: str = Query("", alias="from")):
    settings: Settings = request.app.state.settings
    row = await asyncio.to_thread(_render_row, settings, rid)
    if row is None or row["fmt"] != fmt:
        raise HTTPException(404)
    if from_ != "page":  # the share page's own <img> isn't a view of the clip
        await asyncio.to_thread(_hit, settings, rid)
    path = jobs.output_path(settings, rid, fmt)
    if row["published_url"]:
        if not download:
            return RedirectResponse(row["published_url"], 302)
        if not path.exists():  # fetch it back from R2 so the browser saves it with a name
            try:
                async with httpx.AsyncClient(timeout=30) as http:
                    r = await http.get(row["published_url"])
                r.raise_for_status()
            except httpx.HTTPError:
                return RedirectResponse(row["published_url"], 302)
            return Response(r.content, media_type=jobs.MEDIA_TYPES[fmt], headers={
                "Content-Disposition": f'attachment; filename="{_download_name(rid, fmt)}"',
                "Cache-Control": "public, max-age=86400"})
    if row["r2_evicted_at"] and path.exists():
        request.app.state.render_queue.republish(rid)
    if not path.exists():
        await _ensure_output(request, row)
        try:
            await request.app.state.render_queue.wait(rid, settings.render_timeout_s + 10)
        except asyncio.TimeoutError:
            raise HTTPException(503, "still rendering, try again shortly")
        if not path.exists():
            raise HTTPException(410, "this clip can no longer be rendered")
    janitor.touch(path)
    if download:
        return FileResponse(path, media_type=jobs.MEDIA_TYPES[fmt], filename=_download_name(rid, fmt),
                            headers={"Cache-Control": "public, max-age=86400"})
    # Not immutable: once the clip is published this URL redirects to R2 instead.
    return FileResponse(path, media_type=jobs.MEDIA_TYPES[fmt], headers={"Cache-Control": "public, max-age=3600"})


MY_CLIPS_LIMIT = 200


@router.get("/mine", response_class=HTMLResponse)
def my_clips(request: Request, conn=Depends(get_db), user=Depends(require_user)):
    """The signed-in user's clips, newest first, each with its link to copy."""
    settings: Settings = request.app.state.settings
    rows = conn.execute(
        "SELECT r.*, json_extract(r.recipe_json, '$.fmt') AS fmt, m.kind, m.title, m.year, m.show_title, m.season,"
        " m.episode FROM renders r LEFT JOIN media m ON m.rating_key = r.media_key"
        " WHERE r.user_id IS ? ORDER BY r.created_at DESC LIMIT ?", (user.get("plex_id"), MY_CLIPS_LIMIT + 1)).fetchall()
    clips = []
    for row in rows[:MY_CLIPS_LIMIT]:
        recipe = json.loads(row["recipe_json"])
        local = f"/r/{row['id']}.{row['fmt']}"
        # Only show a picture that's ready: loading one that was cleared would re-render it.
        ready = row["status"] == "done" and (row["published_url"] or jobs.output_path(settings, row["id"], row["fmt"]).exists())
        clips.append({
            "id": row["id"], "fmt": row["fmt"], "status": row["status"], "made": row["created_at"][:10],
            "views": row["hit_count"], "label": catalog.label(row) if row["kind"] else "a title no longer in the library",
            "quote": " ".join(c["text"].replace("\n", " ") for c in recipe.get("captions", [])),
            "thumb": ((row["published_url"] or local) + "?from=page") if ready else None,
            "link": _file_link(request, row),
        })
    return _templates(request).TemplateResponse(request, "mine.html", {"clips": clips, "more": len(rows) > MY_CLIPS_LIMIT})


@router.get("/r/{rid}", response_class=HTMLResponse)
async def result_page(rid: str, request: Request):
    row = await asyncio.to_thread(_render_row, request.app.state.settings, rid)
    if row is None:
        raise HTTPException(404, "not found")
    if row["status"] == "done" and request.session.get("uid") != row["user_id"]:
        await asyncio.to_thread(_hit, request.app.state.settings, rid)  # someone else opened it
    status = await _ensure_output(request, row)
    label = catalog.label(row) if row["kind"] else "a title no longer in the library"
    recipe = json.loads(row["recipe_json"])
    quote = " ".join(c["text"].replace("\n", " ") for c in recipe.get("captions", []))
    sel = recipe.get("source_lines")
    edit_url = f"/clip/{row['media_key']}/{sel[0]}?from={rid}" if sel and row["kind"] else None
    public_url = request.app.state.settings.public_url.rstrip("/")
    local = f"/r/{rid}.{row['fmt']}"
    return _templates(request).TemplateResponse(request, "result.html", {
        "r": row, "status": status, "label": label, "quote": quote, "edit_url": edit_url,
        "file_url": (row["published_url"] or local) + "?from=page",
        "abs_file_url": _file_link(request, row),
        "download_url": local + "?download=1&from=page",
        "public_url": public_url,
    })
