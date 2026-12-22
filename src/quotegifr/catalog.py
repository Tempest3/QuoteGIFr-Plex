"""Browse queries for the scope picker: titles, seasons, episodes."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from .access import EVERYTHING, Access


@dataclass
class Scope:
    """What a search is limited to. All None = whole library."""

    movie: int | None = None
    show: int | None = None
    season: int | None = None
    episode: int | None = None  # episode rating key

    @property
    def media_key(self) -> int | None:
        return self.movie or self.episode

    def is_empty(self) -> bool:
        return not (self.movie or self.show)

    def search_kwargs(self) -> dict:
        if self.media_key:
            return {"media_key": self.media_key}
        if self.show:
            return {"show_key": self.show, "season": self.season}
        return {}


def find_titles(conn: sqlite3.Connection, q: str, limit: int = 20, access: Access = EVERYTHING) -> list[dict]:
    """Movies and shows whose title contains q (case-insensitive)."""
    like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    ok, a = access.clause()
    rows = conn.execute(
        f"""
        SELECT * FROM (
            SELECT 'movie' AS kind, rating_key AS key, title, year,
                   (sub_status = 'indexed') AS searchable, 1 AS items
            FROM media m WHERE kind = 'movie' AND title LIKE ? ESCAPE '\\' AND {ok}
            UNION ALL
            SELECT 'show', show_key, show_title, NULL,
                   SUM(sub_status = 'indexed') > 0, COUNT(*)
            FROM media m WHERE kind = 'episode' AND show_title LIKE ? ESCAPE '\\' AND {ok}
            GROUP BY show_key
        )
        ORDER BY (title LIKE ? ESCAPE '\\') DESC, title COLLATE NOCASE
        LIMIT ?
        """,
        (like, *a, like, *a, like[1:], limit),
    ).fetchall()
    return [dict(r) for r in rows]


def seasons(conn: sqlite3.Connection, show_key: int) -> list[dict]:
    rows = conn.execute(
        "SELECT season, COUNT(*) AS episodes, SUM(sub_status = 'indexed') AS searchable"
        " FROM media WHERE show_key = ? GROUP BY season ORDER BY season",
        (show_key,),
    ).fetchall()
    return [dict(r) for r in rows]


def episodes(conn: sqlite3.Connection, show_key: int, season: int) -> list[dict]:
    rows = conn.execute(
        "SELECT rating_key AS key, episode, title, (sub_status = 'indexed') AS searchable, playable"
        " FROM media WHERE show_key = ? AND season = ? ORDER BY episode",
        (show_key, season),
    ).fetchall()
    return [dict(r) for r in rows]


def media(conn: sqlite3.Connection, key: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM media WHERE rating_key = ?", (key,)).fetchone()


def label(row: sqlite3.Row | dict) -> str:
    if row["kind"] == "episode":
        return f"{row['show_title']} — S{row['season'] or 0:02d}E{row['episode'] or 0:02d} — {row['title']}"
    return f"{row['title']} ({row['year']})" if row["year"] else row["title"]


def describe_scope(conn: sqlite3.Connection, scope: Scope) -> dict | None:
    """Breadcrumb parts for the UI, or None for the whole library. Invalid keys yield None."""
    if scope.movie:
        m = media(conn, scope.movie)
        if not m or m["kind"] != "movie":
            return None
        return {"kind": "movie", "parts": [label(m)], "searchable": m["sub_status"] == "indexed",
                "sub_status": m["sub_status"]}
    if scope.show:
        row = conn.execute("SELECT show_title FROM media WHERE show_key = ? LIMIT 1", (scope.show,)).fetchone()
        if not row:
            return None
        parts = [row["show_title"]]
        if scope.season is not None:
            parts.append(f"Season {scope.season}")
        if scope.episode:
            e = media(conn, scope.episode)
            if not e or e["show_key"] != scope.show:
                return None
            parts.append(f"E{e['episode'] or 0:02d} — {e['title']}")
        return {"kind": "show", "parts": parts, "searchable": True, "sub_status": None}
    return None


# --- browse grids ---------------------------------------------------------------

# Sort like Plex does: ignore a leading "The", "A" or "An".
_SORT = """lower(CASE WHEN {c} LIKE 'The %' THEN substr({c}, 5)
                      WHEN {c} LIKE 'An %' THEN substr({c}, 4)
                      WHEN {c} LIKE 'A %' THEN substr({c}, 3) ELSE {c} END)"""


def browse_tabs(conn: sqlite3.Connection, access: Access = EVERYTHING) -> list[str]:
    """The browse tabs worth offering: "movies" and/or "shows", only if there's something in them."""
    ok, a = access.clause()
    return [tab for tab, kind in (("movies", "movie"), ("shows", "episode"))
            if conn.execute(f"SELECT EXISTS (SELECT 1 FROM media m WHERE kind = ? AND {ok})", (kind, *a)).fetchone()[0]]


def movies_grid(conn: sqlite3.Connection, access: Access = EVERYTHING) -> list[dict]:
    ok, a = access.clause()
    rows = conn.execute(
        "SELECT rating_key AS key, title, original_title, year, sub_status = 'indexed' AS searchable, playable"
        f" FROM media m WHERE kind = 'movie' AND {ok} ORDER BY {_SORT.format(c='title')}, year", a
    ).fetchall()
    return [dict(r) for r in rows]


def shows_grid(conn: sqlite3.Connection, access: Access = EVERYTHING) -> list[dict]:
    ok, a = access.clause()
    rows = conn.execute(
        "SELECT show_key AS key, show_title AS title, COUNT(*) AS episodes,"
        " COUNT(DISTINCT season) AS seasons, SUM(sub_status = 'indexed') > 0 AS searchable"
        f" FROM media m WHERE kind = 'episode' AND {ok} GROUP BY show_key"
        f" ORDER BY {_SORT.format(c='show_title')}", a
    ).fetchall()
    return [dict(r) for r in rows]


def season_grid(conn: sqlite3.Connection, show_key: int) -> list[dict]:
    rows = conn.execute(
        "SELECT season, MAX(season_key) AS key, COUNT(*) AS episodes, SUM(sub_status = 'indexed') AS searchable"
        " FROM media WHERE show_key = ? GROUP BY season ORDER BY season",
        (show_key,),
    ).fetchall()
    return [dict(r) for r in rows]


def artwork_key_known(conn: sqlite3.Connection, key: int, access: Access = EVERYTHING) -> bool:
    """Only proxy artwork for items we know (and this user may see): a movie/episode, a show or a season."""
    ok, a = access.clause()
    return conn.execute(
        f"SELECT EXISTS(SELECT 1 FROM media m WHERE (rating_key = ? OR show_key = ? OR season_key = ?) AND {ok})",
        (key, key, key, *a),
    ).fetchone()[0] == 1
