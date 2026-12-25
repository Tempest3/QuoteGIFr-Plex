"""Library sync (Plex -> media table) and subtitle indexing (-> sub_lines/FTS)."""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, time as dtime
from pathlib import Path
from typing import Callable

import httpx

from . import media_check, index, subs
from .config import Settings
from .pathmap import UnmappedPathError
from .plex import EXTRACT_FORMAT, Item, PlexClient, choose_subtitle, describe_unusable

log = logging.getLogger(__name__)
Progress = Callable[[str], None]


@dataclass
class SyncStats:
    seen: int = 0
    fetched: int = 0
    added: int = 0
    changed: int = 0
    removed: int = 0
    no_subs: int = 0
    seconds: float = 0.0


@dataclass
class IndexStats:
    indexed: int = 0
    failed: int = 0
    lines: int = 0
    missing: int = 0  # titles asked for that Plex no longer has
    seconds: float = 0.0
    errors: list[str] = field(default_factory=list)


# --- sync --------------------------------------------------------------------

def sync_library(
    conn: sqlite3.Connection, plex: PlexClient, settings: Settings,
    full: bool = False, sections: list[int] | None = None, progress: Progress | None = None,
) -> SyncStats:
    """Mirror Plex movies/episodes into `media`, choosing a subtitle track for each.

    Without `full`, only items whose Plex `updatedAt` or video file (path or size) changed are
    re-fetched. Plex often keeps `updatedAt` when a file is renamed or moved, so the file is compared too.
    """
    t0 = time.monotonic()
    st = SyncStats()
    langs = settings.sub_lang_list
    known = {r["rating_key"]: (r["plex_updated_at"], r["file_path"], r["file_size"])
             for r in conn.execute("SELECT rating_key, plex_updated_at, file_path, file_size FROM media")}

    for sec in plex.sections():
        sid = int(sec["key"])
        if sections and sid not in sections:
            continue
        seen_here: set[int] = set()
        todo: list[int] = []
        for md in plex.list_items(sid, sec["type"]):
            key = int(md["ratingKey"])
            seen_here.add(key)
            if full or key not in known or _changed(known[key], md):
                todo.append(key)
        st.seen += len(seen_here)
        if progress:
            progress(f"{sec['title']}: {len(seen_here)} items, {len(todo)} to fetch")

        for i in range(0, len(todo), 100):
            batch = plex.metadata(todo[i:i + 100])
            with conn:
                for md in batch:
                    item = Item.from_metadata(md, sid)
                    if item.kind not in ("movie", "episode"):
                        continue
                    res = _upsert(conn, item, langs, existed=item.rating_key in known, settings=settings)
                    st.fetched += 1
                    st.added += res == "added"
                    st.changed += res == "changed"
                    st.no_subs += res == "none"
            if progress and (i // 100) % 10 == 9:
                progress(f"  {sec['title']}: {min(i + 100, len(todo))}/{len(todo)}")

        stale = [(r[0],) for r in conn.execute("SELECT rating_key FROM media WHERE library_id = ?", (sid,))
                 if r[0] not in seen_here]
        if not seen_here and len(stale) > 25:
            # An empty listing for a populated library is more likely an unmounted
            # disk than a real wipe; keep the index rather than dropping it.
            log.warning("section %s returned no items; not removing %d indexed items", sec["title"], len(stale))
            continue
        with conn:
            conn.executemany("DELETE FROM media WHERE rating_key = ?", stale)
        st.removed += len(stale)

    st.seconds = time.monotonic() - t0
    set_kv(conn, "last_sync", {"at": int(time.time()), "full": full, **asdict(st)})
    return st


def _listed_file(md: dict) -> tuple[str | None, int | None] | None:
    """(path, size) of the first video part in a listing entry, or None if the listing has no parts."""
    media = md.get("Media") or []
    parts = (media[0].get("Part") or []) if media else []
    if not parts:
        return None
    return parts[0].get("file"), _int(parts[0].get("size"))


def _changed(known: tuple[int | None, str | None, int | None], md: dict) -> bool:
    updated, path, size = known
    if updated != _int(md.get("updatedAt")):
        return True
    listed = _listed_file(md)
    return listed is not None and listed != (path, size)


def refresh_item(conn: sqlite3.Connection, settings: Settings, rating_key: int,
                 plex: PlexClient | None = None) -> bool:
    """Re-read one movie or episode from Plex now (e.g. its file was renamed since the last sync).

    Returns True if Plex still has it and the row was updated.
    """
    if not settings.plex_url or not settings.plex_token.get_secret_value():
        return False
    own = plex is None
    if own:
        plex = PlexClient(settings.plex_url, settings.plex_token.get_secret_value(), settings.plex_timeout_s)
    try:
        batch = plex.metadata([rating_key])
    except Exception:  # noqa: BLE001 - Plex unreachable: the caller reports the missing file
        log.warning("couldn't re-read item %s from Plex", rating_key, exc_info=True)
        return False
    finally:
        if own:
            plex.close()
    for md in batch:
        item = Item.from_metadata(md)
        if item.rating_key != rating_key or item.kind not in ("movie", "episode"):
            continue
        with conn:
            _upsert(conn, item, settings.sub_lang_list, existed=True, settings=settings)
        log.info("re-read %s from Plex: now %s", rating_key, item.file_path)
        return True
    return False


def _video_problem(settings: Settings | None, item: Item) -> str | None:
    if not item.file_path or not (item.file_size or 0) > 0:
        return "the video file is missing or empty on the server"
    if settings is None:
        return None
    try:
        local = Path(settings.paths.to_local(item.file_path))
    except UnmappedPathError:
        return None
    try:
        if not local.exists():
            return None  # media not mounted here (e.g. a CLI run elsewhere): don't guess
    except OSError:
        return None  # e.g. a name the filesystem can't represent; never fail a sync over this check
    return media_check.check_video(local)


def _upsert(conn: sqlite3.Connection, item: Item, langs: list[str], existed: bool,
            settings: Settings | None = None) -> str:
    choice = choose_subtitle(item.streams, langs)
    prev = conn.execute(
        "SELECT sub_stream_id, sub_status, plex_updated_at FROM media WHERE rating_key = ?", (item.rating_key,)
    ).fetchone()
    problem = _video_problem(settings, item)
    playable = 0 if problem else 1
    cols = dict(
        kind=item.kind, library_id=item.library_id, title=item.title, year=item.year,
        original_title=item.original_title,
        show_key=item.show_key, show_title=item.show_title, season_key=item.season_key,
        season=item.season, episode=item.episode,
        file_path=item.file_path, file_size=item.file_size, duration_ms=item.duration_ms,
        playable=playable, video_problem=problem, plex_updated_at=item.updated_at,
    )
    if choice is None:
        cols.update(sub_source=None, sub_stream_id=None, sub_stream_index=None, sub_codec=None,
                    sub_lang=None, sub_hi=None, sub_status="none", sub_error=describe_unusable(item.streams))
        outcome = "none"
    else:
        cols.update(sub_source=choice.source, sub_stream_id=choice.stream_id,
                    sub_stream_index=choice.stream_index, sub_codec=choice.codec,
                    sub_lang=choice.lang, sub_hi=int(choice.hearing_impaired))
        same_track = prev is not None and prev["sub_stream_id"] == choice.stream_id
        # A sidecar replaced under the same file name keeps its Plex stream id, and Plex reports no size or date
        # for it. After "Refresh Metadata" only updatedAt moves, so re-read the (small) file then. Embedded tracks
        # are skipped: their contents can only change with the video file, which gives new stream ids.
        refreshed = (choice.source == "plex" and prev is not None and prev["plex_updated_at"] is not None
                     and prev["plex_updated_at"] != item.updated_at)
        if same_track and prev["sub_status"] == "indexed" and not refreshed:
            outcome = "unchanged"
        else:
            cols.update(sub_status="pending", sub_error=None)
            outcome = "changed" if existed else "added"
    if outcome == "none" and prev is not None:
        conn.execute("DELETE FROM sub_lines WHERE media_key = ?", (item.rating_key,))

    names = ", ".join(cols)
    marks = ", ".join("?" for _ in cols)
    updates = ", ".join(f"{c} = excluded.{c}" for c in cols)
    conn.execute(
        f"INSERT INTO media (rating_key, {names}) VALUES (?, {marks}) "
        f"ON CONFLICT (rating_key) DO UPDATE SET {updates}, updated_at = CURRENT_TIMESTAMP",
        (item.rating_key, *cols.values()),
    )
    return outcome


# --- indexing ----------------------------------------------------------------

class _Gone(Exception):
    """Plex no longer has this subtitle track (the file was deleted or replaced since the last sync)."""


def index_pending_plex(
    conn: sqlite3.Connection, plex: PlexClient, settings: Settings,
    limit: int | None = None, workers: int = 4, progress: Progress | None = None,
    keys: list[int] | None = None,
) -> IndexStats:
    """Download sidecar subtitles through Plex and index them. No disk reads on the server's array."""
    t0 = time.monotonic()
    st = IndexStats()
    gone = _index_rows(conn, plex, _pending_rows(conn, limit, keys), workers, progress, st)
    if gone:
        # A track Plex no longer has: the title's subtitles changed since the last sync, and its updatedAt often
        # didn't move. Read the title again and index whatever track it has now (once; no retry loop).
        log.info("%d subtitle tracks are gone from Plex; re-reading those titles", len(gone))
        _upsert_from_plex(conn, plex, settings, gone)
        _index_rows(conn, plex, _pending_rows(conn, None, gone), workers, None, st, retrying=True)
    st.seconds = time.monotonic() - t0
    return st


def _pending_rows(conn: sqlite3.Connection, limit: int | None, keys: list[int] | None) -> list:
    sql = "SELECT rating_key, sub_stream_id, sub_codec FROM media WHERE sub_status = 'pending' AND sub_source = 'plex'"
    args: list = []
    if keys is not None:
        sql += f" AND rating_key IN ({','.join('?' * len(keys))})" if keys else " AND 0"
        args += keys
    sql += " ORDER BY rating_key" + (" LIMIT ?" if limit else "")
    return conn.execute(sql, args + ([limit] if limit else [])).fetchall()


def _index_rows(conn, plex: PlexClient, rows: list, workers: int, progress: Progress | None, st: IndexStats,
                retrying: bool = False) -> list[int]:
    """Download and store these rows' subtitles. Returns the keys whose track Plex no longer has."""
    def fetch(row):
        try:
            try:
                data = plex.download_stream(row["sub_stream_id"])
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 404:
                    raise _Gone(f"Plex no longer has subtitle track {row['sub_stream_id']}") from e
                raise
            text = subs.decode(data)
            fmt = {"ass": "ass", "ssa": "ssa", "webvtt": "vtt", "vtt": "vtt"}.get(row["sub_codec"], None)
            return row, subs.parse(text, fmt=fmt), None
        except Exception as e:  # noqa: BLE001 - recorded per item
            return row, e if isinstance(e, _Gone) else None, f"{type(e).__name__}: {e}"[:300]

    gone = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for n, (row, lines, err) in enumerate(pool.map(fetch, rows), 1):
            if isinstance(lines, _Gone) and not retrying:
                gone.append(row["rating_key"])
            else:
                _store(conn, row["rating_key"], None if isinstance(lines, _Gone) else lines, err, st)
            if progress and n % 500 == 0:
                progress(f"  indexed {n}/{len(rows)}")
    return gone


def _upsert_from_plex(conn: sqlite3.Connection, plex: PlexClient, settings: Settings, keys: list[int]) -> set[int]:
    """Fetch these titles' full details from Plex and store them (new subtitle track included).

    Returns the keys Plex still has.
    """
    found = set()
    for i in range(0, len(keys), 100):
        batch = plex.metadata(keys[i:i + 100])
        with conn:
            for md in batch:
                item = Item.from_metadata(md)
                if item.kind in ("movie", "episode"):
                    _upsert(conn, item, settings.sub_lang_list, existed=True, settings=settings)
                    found.add(item.rating_key)
    return found


def reread_subtitles(conn: sqlite3.Connection, plex: PlexClient, settings: Settings, keys: list[int]) -> IndexStats:
    """Read these titles from Plex again and download their sidecar subtitles again, even if nothing looks changed.

    For a file replaced under the same name: Plex keeps its stream id and updatedAt, and reports no size or date,
    so nothing else notices. Embedded tracks are left alone (re-extracting reads the whole video file).
    Titles Plex no longer has are counted in `missing` and otherwise left as they are; the next sync removes them.
    """
    found = _upsert_from_plex(conn, plex, settings, keys)
    missing = len(set(keys) - found)
    keys = [k for k in keys if k in found]
    with conn:
        conn.executemany("UPDATE media SET sub_status = 'pending', sub_error = NULL"
                         " WHERE rating_key = ? AND sub_source = 'plex'", [(k,) for k in keys])
    st = index_pending_plex(conn, plex, settings, keys=keys)
    st.missing = missing
    return st


def check_subtitle_tracks(conn: sqlite3.Connection, plex: PlexClient, settings: Settings) -> int:
    """Compare every title's subtitle tracks with Plex's, and take up any that changed. Returns how many changed.

    The library listing that each sync starts from has no streams, so a subtitle file added, deleted or renamed
    without the title's updatedAt moving goes unseen. This fetches full details for everything (about one request
    per 100 titles, from Plex's database only), and only stores titles whose chosen track differs, so the video
    files aren't touched. Sidecars that failed last time are tried again.
    """
    langs = settings.sub_lang_list
    known = {r["rating_key"]: (r["sub_stream_id"], r["sub_status"], r["sub_source"])
             for r in conn.execute("SELECT rating_key, sub_stream_id, sub_status, sub_source FROM media"
                                   " WHERE kind IN ('movie', 'episode')")}
    keys = list(known)
    changed = kept = 0
    for i in range(0, len(keys), 100):
        batch = plex.metadata(keys[i:i + 100])
        with conn:
            for md in batch:
                item = Item.from_metadata(md)
                if item.rating_key not in known or item.kind not in ("movie", "episode"):
                    continue
                choice = choose_subtitle(item.streams, langs)
                stream_id, status, source = known[item.rating_key]
                if (choice.stream_id if choice else None) != stream_id:
                    if source == "plex" and status == "indexed" and (choice is None or choice.source != "plex"):
                        # Never trade an indexed subtitle file for nothing or for a built-in track here: a file
                        # Plex suddenly reads as another language (".hi.srt" taken as Hindi) would wipe the lines,
                        # or send the whole video file to be read for its built-in track. A title refetched by the
                        # normal sync (its updatedAt moved) still takes the change.
                        kept += 1
                        continue
                    _upsert(conn, item, langs, existed=True, settings=settings)
                    changed += 1
                elif status == "error" and source == "plex":
                    conn.execute("UPDATE media SET sub_status = 'pending', sub_error = NULL WHERE rating_key = ?",
                                 (item.rating_key,))
                    changed += 1
    if kept:
        log.warning("subtitle track check: kept the indexed subtitle file of %d titles whose English sidecar "
                    "Plex no longer lists (renamed or mislabelled?)", kept)
    set_kv(conn, "last_track_check", {"at": int(time.time()), "changed": changed, "kept": kept})
    return changed


def in_window(window: str, now: datetime | None = None) -> bool:
    """True if now (local time) is inside 'HH:MM-HH:MM' (may wrap midnight). Empty = always."""
    if not window.strip():
        return True
    a, b = (dtime.fromisoformat(x.strip()) for x in window.split("-"))
    t = (now or datetime.now()).time()
    return a <= t < b if a <= b else (t >= a or t < b)


def extract_embedded(
    conn: sqlite3.Connection, settings: Settings, limit: int | None = None,
    rating_keys: list[int] | None = None, progress: Progress | None = None,
) -> IndexStats:
    """Extract embedded text subtitle tracks with ffmpeg and index them.

    Reads the whole media file (subtitles are interleaved), so run it in the
    index window or for single titles on demand. Results are cached in /config/subs.
    """
    t0 = time.monotonic()
    st = IndexStats()
    sql = ("SELECT rating_key, file_path, sub_stream_id, sub_stream_index, sub_codec, plex_updated_at"
           " FROM media WHERE sub_status = 'pending' AND sub_source = 'embedded' AND playable = 1")
    args: list = []
    if rating_keys:
        sql += f" AND rating_key IN ({','.join('?' for _ in rating_keys)})"
        args += rating_keys
    sql += " ORDER BY rating_key" + (" LIMIT ?" if limit else "")
    if limit:
        args.append(limit)
    for row in conn.execute(sql, args).fetchall():
        fmt = EXTRACT_FORMAT.get(row["sub_codec"], "srt")
        cache = settings.subs_dir / f"{row['rating_key']}-{row['sub_stream_id']}-{row['plex_updated_at']}.{fmt}"
        try:
            if not cache.exists():
                src = settings.paths.to_local(row["file_path"])
                if not os.path.exists(src):
                    raise FileNotFoundError(src)
                _ffmpeg_extract(Path(src), row["sub_stream_index"], fmt, cache)
            lines = subs.load(cache)
            err = None
        except (UnmappedPathError, FileNotFoundError, subprocess.SubprocessError, OSError, ValueError) as e:
            lines, err = None, f"{type(e).__name__}: {e}"[:300]
        _store(conn, row["rating_key"], lines, err, st)
        if progress:
            progress(f"  extracted {row['rating_key']}: {'ok' if err is None else err}")
    st.seconds = time.monotonic() - t0
    return st


def _ffmpeg_extract(src: Path, stream_index: int | None, fmt: str, out: Path) -> None:
    if stream_index is None:
        raise ValueError("Plex did not report a stream index")
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".part")
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
           "-i", str(src), "-map", f"0:{stream_index}", "-f", fmt, str(tmp)]
    if shutil.which("nice"):
        cmd = ["nice", "-n", "15", *cmd]
    if shutil.which("ionice"):
        cmd = ["ionice", "-c", "3", *cmd]
    subprocess.run(cmd, check=True, capture_output=True, timeout=3600)
    tmp.replace(out)


def _store(conn: sqlite3.Connection, key: int, lines: list[subs.Line] | None, err: str | None, st: IndexStats) -> None:
    if err is None and not lines:
        err = "subtitle track parsed to zero lines"
    if err is None:
        st.lines += index.replace_lines(conn, key, lines)
        st.indexed += 1
    else:
        with conn:
            conn.execute("UPDATE media SET sub_status = 'error', sub_error = ? WHERE rating_key = ?", (err, key))
        st.failed += 1
        if len(st.errors) < 20:
            st.errors.append(f"{key}: {err}")


# --- misc --------------------------------------------------------------------

def set_kv(conn: sqlite3.Connection, key: str, value) -> None:
    with conn:
        conn.execute("INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                     (key, json.dumps(value)))


def get_kv(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def library_stats(conn: sqlite3.Connection) -> dict:
    rows = conn.execute(
        "SELECT kind, sub_status, COALESCE(sub_source, '-') AS src, COUNT(*) AS n FROM media GROUP BY 1, 2, 3"
    ).fetchall()
    return {
        "media": [dict(r) for r in rows],
        "lines": conn.execute("SELECT COUNT(*) FROM sub_lines").fetchone()[0],
        "unplayable": conn.execute("SELECT COUNT(*) FROM media WHERE playable = 0").fetchone()[0],
        "last_sync": get_kv(conn, "last_sync"),
    }


def _int(v) -> int | None:
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None
