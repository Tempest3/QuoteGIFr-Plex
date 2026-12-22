"""Render queue: creates render rows from user selections and runs ffmpeg jobs."""

from __future__ import annotations

import asyncio
import logging
import shutil
import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path

from . import catalog, db, index, indexer, publish, render, subs
from .config import Settings
from .pathmap import UnmappedPathError
from .render import CaptionIn, Recipe, RenderError, render_clip

log = logging.getLogger(__name__)

MEDIA_TYPES = publish.MEDIA_TYPES


class QueueFull(RuntimeError):
    pass


@dataclass
class ClipRequest:
    """A selection made in the UI: a run of subtitle lines plus padding."""

    media_key: int
    start_idx: int
    end_idx: int
    pad_before_ms: int = 250
    pad_after_ms: int = 400
    burn_captions: bool = True
    caption_size: str = "m"
    fmt: str = "gif"
    width: int = 480
    fps: int = 12
    start_row: int = 0           # first row used of the first line (rows run top to bottom in time)
    end_row: int | None = None   # last row used of the last line; None = its last row
    start_ms: int | None = None  # fine trim; defaults to first line start - pad_before
    end_ms: int | None = None    # fine trim; defaults to last line end + pad_after
    captions: dict[int, str] | None = None  # per-line caption text overrides, keyed by line idx


TRIM_WINDOW_MS = 5000  # how far trims may reach beyond the selected lines


def build_recipe(conn: sqlite3.Connection, req: ClipRequest, max_clip_ms: int) -> Recipe:
    """Turn a line selection into a validated Recipe. Raises ValueError with a user-facing message."""
    m = catalog.media(conn, req.media_key)
    if m is None:
        raise ValueError("unknown title")
    if not m["playable"]:
        raise ValueError("can't make clips of this title: " + (m["video_problem"] or "the video file is missing on the server"))
    if req.end_idx < req.start_idx:
        raise ValueError("end line is before start line")
    if req.end_idx - req.start_idx > 40:
        raise ValueError("too many lines selected")
    lines = index.context(conn, req.media_key, req.start_idx, 0, req.end_idx - req.start_idx)
    if not lines or lines[0].idx != req.start_idx or lines[-1].idx != req.end_idx:
        raise ValueError("those subtitle lines don't exist")
    first_rows, last_rows = subs.split_rows(lines[0].text), subs.split_rows(lines[-1].text)
    start_row = req.start_row
    end_row = len(last_rows) - 1 if req.end_row is None else req.end_row
    if not (0 <= start_row < len(first_rows) and 0 <= end_row < len(last_rows)) or (len(lines) == 1 and end_row < start_row):
        raise ValueError("those rows of the subtitle lines don't exist")
    if req.start_ms is None or req.end_ms is None:
        first_start = subs.row_times(lines[0].start_ms, lines[0].end_ms, first_rows)[start_row][0]
        last_end = subs.row_times(lines[-1].start_ms, lines[-1].end_ms, last_rows)[end_row][1]
        start = max(0, first_start - max(0, min(req.pad_before_ms, 3000)))
        end = last_end + max(0, min(req.pad_after_ms, 3000))
    else:
        lo = max(0, lines[0].start_ms - TRIM_WINDOW_MS)
        hi = lines[-1].end_ms + TRIM_WINDOW_MS
        if not (lo <= req.start_ms < req.end_ms <= hi):
            raise ValueError("the trim must stay within a few seconds of the selected lines")
        start, end = req.start_ms, req.end_ms
    if m["duration_ms"]:
        end = min(end, m["duration_ms"])
    # Only the selected lines: padding must not drag in a flash of the neighbouring line.
    # A line's caption is the rows chosen from it, unless the user rewrote it. It's shown for the whole line's time
    # (clipped to the clip), since the rows' own times are only estimates.
    overrides = req.captions or {}
    caps = []
    for i, ln in enumerate(lines):
        text = overrides.get(ln.idx, selected_text(ln.text, i == 0, i == len(lines) - 1, start_row, end_row))[:200]
        if text.strip():
            caps.append(CaptionIn(start_ms=ln.start_ms, end_ms=ln.end_ms, text=text, idx=ln.idx))
    recipe = Recipe(media_key=req.media_key, start_ms=start, end_ms=end, captions=caps,
                    burn_captions=req.burn_captions, caption_size=req.caption_size, fmt=req.fmt, width=req.width, fps=req.fps,
                    source_lines=(req.start_idx, req.end_idx), source_rows=(start_row, end_row))
    recipe.check_limits(max_clip_ms, m["duration_ms"])
    return recipe


def selected_text(text: str, first: bool, last: bool, start_row: int, end_row: int) -> str:
    """The rows of one line that a selection covers, as caption text."""
    rows = subs.split_rows(text)
    lo = start_row if first else 0
    hi = end_row if last else len(rows) - 1
    return "\n".join(rows[lo:hi + 1])


def create_render(conn: sqlite3.Connection, recipe: Recipe, user_id: int | None) -> str:
    rid = uuid.uuid4().hex
    with conn:
        conn.execute(
            "INSERT INTO renders (id, user_id, media_key, start_ms, end_ms, recipe_json) VALUES (?, ?, ?, ?, ?, ?)",
            (rid, user_id, recipe.media_key, recipe.start_ms, recipe.end_ms, recipe.model_dump_json()),
        )
    return rid


def resolve_source(conn: sqlite3.Connection, settings: Settings, media_key: int) -> tuple[sqlite3.Row, Path]:
    """Media row and the local path of its video file. Raises FileNotFoundError with a user-facing message."""
    m = catalog.media(conn, media_key)
    if m is None or not m["file_path"]:
        raise FileNotFoundError("this title is no longer in the Plex library")
    src = Path(settings.paths.to_local(m["file_path"]))
    if not m["playable"] or not src.exists():
        # The file may have been renamed or moved since the last sync: ask Plex for its current one.
        if indexer.refresh_item(conn, settings, media_key):
            m = catalog.media(conn, media_key)
            if m is None or not m["file_path"]:
                raise FileNotFoundError("this title is no longer in the Plex library")
            src = Path(settings.paths.to_local(m["file_path"]))
    if not m["playable"]:
        raise FileNotFoundError(m["video_problem"] or "the video file is missing on the server")
    if not src.exists():
        raise FileNotFoundError("video file not found on the server")
    return m, src


def output_path(settings: Settings, rid: str, fmt: str) -> Path:
    return settings.renders_dir / f"{rid}.{fmt}"


class RenderQueue:
    """Runs renders with bounded concurrency. Must be used from the event loop thread."""

    def __init__(self, settings: Settings, max_pending: int = 20):
        self.settings = settings
        self.max_pending = max_pending
        self._sem = asyncio.Semaphore(settings.render_concurrency)
        self.accel = render.detect_accel(settings.hwaccel, settings.vaapi_device, settings.ffmpeg_threads)
        log.info("render pipeline: %s", self.accel)
        self._tasks: dict[str, asyncio.Task] = {}
        self.publisher = publish.make_publisher(settings)
        if self.publisher:
            log.info("publishing finished clips to R2 at %s", settings.r2_public_base_url)

    def pending(self) -> int:
        return sum(1 for t in self._tasks.values() if not t.done())

    def submit(self, rid: str) -> asyncio.Task:
        task = self._tasks.get(rid)
        if task and not task.done():
            return task
        if self.pending() >= self.max_pending:
            raise QueueFull("the render queue is full, try again in a minute")
        task = asyncio.create_task(self._run(rid))
        self._tasks[rid] = task
        task.add_done_callback(lambda _t: self._tasks.pop(rid, None) if self._tasks.get(rid) is _t else None)
        return task

    async def wait(self, rid: str, timeout: float) -> None:
        task = self._tasks.get(rid)
        if task:
            await asyncio.wait_for(asyncio.shield(task), timeout)

    async def _run(self, rid: str) -> None:
        async with self._sem:
            await asyncio.to_thread(self._set, rid, "running", None, None)
            work = self.settings.tmp_dir / rid
            try:
                recipe, src = await asyncio.to_thread(self._load, rid)
                size = await render_clip(
                    src, recipe, output_path(self.settings, rid, recipe.fmt), work, self.settings.fonts_dir,
                    max_clip_ms=self.settings.max_clip_ms, timeout_s=self.settings.render_timeout_s,
                    accel=self.accel,
                )
                if self.publisher:  # before "done", so the result page shows the R2 link straight away
                    await asyncio.to_thread(self._set, rid, "running", None, size)
                    await asyncio.to_thread(self._publish, rid)
                await asyncio.to_thread(self._set, rid, "done", None, size)
            except (RenderError, ValueError, FileNotFoundError, UnmappedPathError) as e:
                log.warning("render %s failed: %s", rid, e)
                await asyncio.to_thread(self._set, rid, "error", str(e)[:500], None)
            except Exception as e:  # noqa: BLE001
                log.exception("render %s crashed", rid)
                await asyncio.to_thread(self._set, rid, "error", f"internal error: {type(e).__name__}", None)
            finally:
                shutil.rmtree(work, ignore_errors=True)

    def republish(self, rid: str) -> None:
        """Put a clip that was evicted from R2 back, from its still-cached local file (in the background)."""
        if not self.publisher or rid in self._tasks:
            return
        task = asyncio.create_task(asyncio.to_thread(self._publish, rid, False))
        self._tasks[rid] = task
        task.add_done_callback(lambda _t: self._tasks.pop(rid, None) if self._tasks.get(rid) is _t else None)

    def _publish(self, rid: str, rendering: bool = True) -> None:
        conn = db.connect(self.settings.db_path)
        try:
            publish.publish_render(conn, self.settings, self.publisher, rid, rendering=rendering)
        except publish.PublishError:
            pass  # already logged and recorded; retried by the janitor loop
        except Exception:  # noqa: BLE001 - the clip still works locally; retried later
            log.exception("publishing %s crashed", rid)
        finally:
            conn.close()

    def _load(self, rid: str) -> tuple[Recipe, Path]:
        conn = db.connect(self.settings.db_path)
        try:
            row = conn.execute("SELECT recipe_json, media_key FROM renders WHERE id = ?", (rid,)).fetchone()
            recipe = Recipe.model_validate_json(row["recipe_json"])
            _, src = resolve_source(conn, self.settings, row["media_key"])
            return recipe, src
        finally:
            conn.close()

    def _set(self, rid: str, status: str, error: str | None, size: int | None) -> None:
        conn = db.connect(self.settings.db_path)
        try:
            with conn:
                conn.execute(
                    "UPDATE renders SET status = ?, error = ?, bytes = COALESCE(?, bytes),"
                    " finished_at = CASE WHEN ? IN ('done', 'error') THEN CURRENT_TIMESTAMP END WHERE id = ?",
                    (status, error, size, status, rid),
                )
        finally:
            conn.close()
