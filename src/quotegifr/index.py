"""Subtitle line storage and full-text search (SQLite FTS5)."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import Iterable

from .access import EVERYTHING, Access
from .subs import Line

# Sentinels wrap matched terms in snippets; templates escape, then turn them into <mark>.
HL_OPEN, HL_CLOSE = "\x02", "\x03"

_PHRASE = re.compile(r'"([^"]*)"')
_WORD = re.compile(r"[\w']+", re.UNICODE)


def replace_lines(conn: sqlite3.Connection, media_key: int, lines: Iterable[Line]) -> int:
    with conn:
        conn.execute("DELETE FROM sub_lines WHERE media_key = ?", (media_key,))
        cur = conn.executemany(
            "INSERT INTO sub_lines (media_key, idx, start_ms, end_ms, text) VALUES (?, ?, ?, ?, ?)",
            ((media_key, ln.idx, ln.start_ms, ln.end_ms, ln.text) for ln in lines),
        )
        conn.execute(
            "UPDATE media SET sub_status = 'indexed', sub_error = NULL, indexed_at = CURRENT_TIMESTAMP,"
            " updated_at = CURRENT_TIMESTAMP WHERE rating_key = ?",
            (media_key,),
        )
    return cur.rowcount


def to_fts_query(user_query: str, prefix: bool = False) -> str | None:
    """Turn free text into a safe FTS5 query.

    "quoted parts" become phrases; other words are ANDed. With prefix=True
    (search-as-you-type) a bare word at the very end also matches as a prefix.
    """
    phrases = [p.strip() for p in _PHRASE.findall(user_query) if p.strip()]
    rest = _PHRASE.sub(" ", user_query)
    words = [w.strip("'") for w in _WORD.findall(rest)]
    words = [w for w in words if w]
    terms = [_quote(p) for p in phrases]
    for i, w in enumerate(words):
        term = _quote(w)
        if prefix and i == len(words) - 1 and _ends_in_word(user_query):
            term += "*"
        terms.append(term)
    return " ".join(terms) or None


# Words so common that a whole-library search for only these scans millions of rows.
STOPWORDS = frozenset("""
a an and are as at be but by do for from go he her him his i if in is it its me my no not of oh
ok on or our she so that the them then there they this to up us was we what when who why yes you your
""".split())


def too_broad(user_query: str) -> bool:
    """True for unquoted queries made only of very common words (e.g. "the", "it is")."""
    if '"' in user_query:
        return False
    words = [w.strip("'").lower() for w in _WORD.findall(user_query)]
    return bool(words) and all(w in STOPWORDS for w in words)


def _ends_in_word(user_query: str) -> bool:
    return not user_query.rstrip().endswith('"')


def _quote(s: str) -> str:
    return '"' + s.replace('"', '""') + '"'


@dataclass
class Hit:
    media_key: int
    idx: int
    start_ms: int
    end_ms: int
    text: str
    snippet: str
    kind: str
    title: str
    year: int | None
    show_title: str | None
    season: int | None
    episode: int | None
    loose: int = 0  # 1 = all words matched but not as a phrase

    @property
    def label(self) -> str:
        if self.kind == "episode":
            return f"{self.show_title} — S{self.season or 0:02d}E{self.episode or 0:02d} — {self.title}"
        return f"{self.title} ({self.year})" if self.year else self.title


def search(
    conn: sqlite3.Connection,
    query: str,
    *,
    media_key: int | None = None,
    show_key: int | None = None,
    season: int | None = None,
    library_id: int | None = None,
    access: Access = EVERYTHING,
    limit: int = 50,
    offset: int = 0,
    prefix: bool = False,
) -> list[Hit]:
    fts = to_fts_query(query, prefix=prefix)
    if not fts:
        return []
    # Relevance tiers instead of raw bm25 (whose tiny differences mostly reward short lines):
    #   0 = the query's words appear as one contiguous phrase, 1 = all words, anywhere.
    # Within a tier, results are in natural order: title, season, episode, timestamp.
    phrase = phrase_query(query, prefix=prefix)
    tiered = bool(phrase and phrase != fts)
    where = ["sub_fts MATCH ?"]
    args: list = [fts]
    for col, val in (("m.rating_key", media_key), ("m.show_key", show_key),
                     ("m.season", season), ("m.library_id", library_id)):
        if val is not None:
            where.append(f"{col} = ?")
            args.append(val)
    if not access.unrestricted:
        ok, a = access.clause("m")
        where.append(ok)
        args += a
    # Only read this title's stretch of the index. Without it every search walks the whole library's matches
    # first, which is too slow to do on each keystroke. (Rows outside the title are still filtered by `where`.)
    span, span_args = "", []
    if media_key is not None or show_key is not None:
        keys = [(c, v) for c, v in (("rating_key", media_key), ("show_key", show_key), ("season", season)) if v is not None]
        lo, hi = conn.execute(
            "SELECT MIN(id), MAX(id) FROM sub_lines WHERE media_key IN"
            f" (SELECT rating_key FROM media WHERE {' AND '.join(f'{c} = ?' for c, _ in keys)})",
            [v for _, v in keys]).fetchone()
        if lo is None:
            return []
        span, span_args = " AND sub_fts.rowid BETWEEN ? AND ?", [lo, hi]
    # The phrase set is materialized separately: referencing sub_fts twice in one
    # query block made SQLite drop matching rows.
    sql = f"""
        WITH phrase(id) AS MATERIALIZED (
            SELECT rowid FROM sub_fts WHERE {"sub_fts MATCH ?" + span if tiered else "0"}
        )
        SELECT l.media_key, l.idx, l.start_ms, l.end_ms, l.text,
               snippet(sub_fts, 0, '{HL_OPEN}', '{HL_CLOSE}', '…', 16) AS snippet,
               m.kind, m.title, m.year, m.show_title, m.season, m.episode,
               {"p.id IS NULL" if tiered else "0"} AS loose
        FROM sub_fts
        JOIN sub_lines l ON l.id = sub_fts.rowid
        JOIN media m ON m.rating_key = l.media_key
        LEFT JOIN phrase p ON p.id = l.id
        WHERE {' AND '.join(where)}{span}
        ORDER BY p.id IS NULL, COALESCE(m.show_title, m.title) COLLATE NOCASE, m.year, m.show_key,
                 m.season, m.episode, l.start_ms
        LIMIT ? OFFSET ?
    """
    tier_args = [phrase, *span_args] if tiered else []
    return [Hit(**dict(r)) for r in conn.execute(sql, [*tier_args, *args, *span_args, limit, offset])]


def phrase_query(user_query: str, prefix: bool = False) -> str | None:
    """All of the query's words, in order, as a single FTS5 phrase (quotes ignored).
    With prefix=True an unfinished last word still counts as part of the phrase."""
    words = [w.strip("'") for w in _WORD.findall(user_query.replace('"', " "))]
    words = [w for w in words if w]
    if len(words) < 2:
        return None
    return _quote(" ".join(words)) + ("*" if prefix and _ends_in_word(user_query) else "")


def context(conn: sqlite3.Connection, media_key: int, idx: int, before: int = 5, after: int = 5) -> list[Line]:
    """Lines around idx, used by the scrubber."""
    rows = conn.execute(
        "SELECT idx, start_ms, end_ms, text FROM sub_lines"
        " WHERE media_key = ? AND idx BETWEEN ? AND ? ORDER BY idx",
        (media_key, idx - before, idx + after),
    )
    return [Line(**dict(r)) for r in rows]


def lines_between(conn: sqlite3.Connection, media_key: int, start_ms: int, end_ms: int) -> list[Line]:
    """Lines overlapping [start_ms, end_ms), for default clip captions."""
    rows = conn.execute(
        "SELECT idx, start_ms, end_ms, text FROM sub_lines"
        " WHERE media_key = ? AND end_ms > ? AND start_ms < ? ORDER BY idx",
        (media_key, start_ms, end_ms),
    )
    return [Line(**dict(r)) for r in rows]
