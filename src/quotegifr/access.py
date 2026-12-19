"""Per-user content limits: each user only sees the titles the Plex server shares with them.

At sign-in, the server's libraries are listed with the user's own access token for this server,
so Plex applies every restriction itself (shared libraries, label filters, age ratings). Titles
given one by one with Plex's "Grant access" don't show up that way; they're read from plex.tv's
list of the owner's shares (`granted_items`) and added. What they can see is stored in
`user_access` as grants:
  all      everything (sign-in without server access allowed by REQUIRE_SERVER_ACCESS=false)
  section  a whole library, so titles added to it later are included
  show     one show (all its seasons and episodes, including future ones)
  movie    one movie
Admins (the server owner included) aren't limited. The grants are refreshed at each sign-in
and, once they're older than ACCESS_MAX_AGE_DAYS, the user is asked to sign in again.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass

from .plex import PlexClient

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Access:
    """What a request may see. plex_id None = everything."""

    plex_id: int | None = None

    @property
    def unrestricted(self) -> bool:
        return self.plex_id is None

    def clause(self, m: str = "m") -> tuple[str, list]:
        """SQL condition (and its arguments) on the media table aliased `m`."""
        if self.plex_id is None:
            return "1", []
        return (
            "EXISTS (SELECT 1 FROM user_access a WHERE a.plex_id = ? AND ("
            "a.kind = 'all'"
            f" OR (a.kind = 'section' AND a.key = {m}.library_id)"
            f" OR (a.kind = 'show' AND a.key = {m}.show_key)"
            f" OR (a.kind = 'movie' AND a.key = {m}.rating_key)))",
            [self.plex_id],
        )

    def can_see_media(self, conn: sqlite3.Connection, key: int) -> bool:
        if self.plex_id is None:
            return True
        c, args = self.clause()
        return conn.execute(f"SELECT EXISTS(SELECT 1 FROM media m WHERE m.rating_key = ? AND {c})",
                            [key, *args]).fetchone()[0] == 1

    def can_see_show(self, conn: sqlite3.Connection, show_key: int) -> bool:
        if self.plex_id is None:
            return True
        c, args = self.clause()
        return conn.execute(f"SELECT EXISTS(SELECT 1 FROM media m WHERE m.show_key = ? AND {c})",
                            [show_key, *args]).fetchone()[0] == 1


EVERYTHING = Access()


def for_user(user: dict) -> Access:
    if user.get("is_admin") or user.get("plex_id") is None:
        return EVERYTHING
    return Access(int(user["plex_id"]))


# --- working out what a user can see ------------------------------------------------------

def _top_level_keys(plex: PlexClient, section_id: int, section_type: str) -> dict[int, str]:
    """rating key -> title of every movie / show in a section, as this client's token sees it."""
    out = {}
    for md in plex.list_items(section_id, section_type, top_level=True):
        out[int(md["ratingKey"])] = md.get("title") or ""
    return out


def compute_grants(conn: sqlite3.Connection, plex_as_user: PlexClient) -> tuple[list[tuple[str, int]], list[str]]:
    """Library grants for the user whose server token `plex_as_user` carries, and their names."""
    grants: list[tuple[str, int]] = []
    names: list[str] = []
    for sec in plex_as_user.sections():
        sid, stype = int(sec["key"]), sec["type"]
        visible = _top_level_keys(plex_as_user, sid, stype)
        if not visible:
            continue
        if stype == "movie":
            known = {r[0] for r in conn.execute(
                "SELECT rating_key FROM media WHERE library_id = ? AND kind = 'movie'", (sid,))}
        else:
            known = {r[0] for r in conn.execute(
                "SELECT DISTINCT show_key FROM media WHERE library_id = ? AND kind = 'episode'", (sid,))}
        if known and known <= set(visible):
            grants.append(("section", sid))
            names.append(f"all of {sec.get('title') or 'a library'}")
        else:
            kind = "movie" if stype == "movie" else "show"
            grants += [(kind, k) for k in visible]
            names += sorted(visible.values(), key=str.casefold)
    return grants, names


def item_grants(items: list[dict]) -> tuple[list[tuple[str, int]], list[str]]:
    """Grants for titles given one by one ("Grant access"). Whole shows and movies only: a single
    season or episode is skipped (logged) rather than widened to its whole show."""
    grants, names = [], []
    for it in items:
        if it["type"] in ("show", "movie"):
            grants.append((it["type"], it["key"]))
            names.append(it["title"])
        else:
            log.warning("granted %s %r (%s) isn't supported yet; not shown", it["type"], it["title"], it["key"])
    return grants, sorted(names, key=str.casefold)


def summarize(names: list[str]) -> str:
    names = list(dict.fromkeys(names))  # drop duplicates, keep order
    if not names:
        return "nothing"
    if len(names) <= 4:
        return ", ".join(names)
    return ", ".join(names[:3]) + f" and {len(names) - 3} more"


def store_grants(conn: sqlite3.Connection, plex_id: int, grants: list[tuple[str, int]], summary: str) -> None:
    with conn:
        conn.execute("DELETE FROM user_access WHERE plex_id = ?", (plex_id,))
        conn.executemany("INSERT OR IGNORE INTO user_access (plex_id, kind, key) VALUES (?, ?, ?)",
                         [(plex_id, k, v) for k, v in grants])
        conn.execute("UPDATE users SET access_checked_at = CURRENT_TIMESTAMP, access_summary = ?"
                     " WHERE plex_id = ?", (summary, plex_id))


def needs_refresh(conn: sqlite3.Connection, user: dict, max_age_days: float) -> bool:
    """True if a limited user's grants are missing or too old (they must sign in again)."""
    if for_user(user).unrestricted:
        return False
    checked = user.get("access_checked_at")
    if not checked:
        return True
    return conn.execute("SELECT julianday('now') - julianday(?) > ?", (checked, max_age_days)).fetchone()[0] == 1
