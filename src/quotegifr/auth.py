"""Plex sign-in, approval gate, admin page and per-user rate limits.

Flow (the plex.tv PIN steps run in the user's browser, so Plex sees the sign-in coming from
where the user is, not from this server): /login creates a PIN on plex.tv and sends the
browser to app.plex.tv -> back on /auth/callback the browser fetches the PIN's token and posts
it to POST /auth/token -> this server checks who it is and what they may see, records them.
Only the Plex user id is kept in the signed session cookie; user tokens are discarded.
"""

from __future__ import annotations

import collections
import logging
import secrets
import sqlite3
import threading
import time
import uuid
from urllib.parse import quote, urlsplit

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from . import __version__, access, catalog, indexer, publish
from .config import Settings
from .deps import get_db, get_settings
from .plex import PlexClient
from .plextv import PlexTV

log = logging.getLogger(__name__)
router = APIRouter()


class AuthRedirect(Exception):
    """Raised by dependencies on HTML routes; turned into a 303 by an app exception handler."""

    def __init__(self, url: str):
        self.url = url


# --- server identity (cached) ------------------------------------------------------

class ServerInfo:
    """machineIdentifier of our Plex server and the plex.tv id of its owner, fetched once."""

    def __init__(self, settings: Settings, plextv: PlexTV):
        self.settings, self.plextv = settings, plextv
        self._machine_id: str | None = None
        self._owner_id: int | None = None
        self._lock = threading.Lock()

    def machine_id(self) -> str:
        with self._lock:
            if self._machine_id is None:
                plex = PlexClient(self.settings.plex_url, self.settings.plex_token.get_secret_value(), 15)
                try:
                    self._machine_id = plex.identity()["machineIdentifier"]
                finally:
                    plex.close()
            return self._machine_id

    def owner_id(self) -> int:
        with self._lock:
            if self._owner_id is None:
                self._owner_id = self.plextv.user(self.settings.plex_token.get_secret_value())["id"]
            return self._owner_id


def client_id(conn: sqlite3.Connection) -> str:
    """Stable X-Plex-Client-Identifier for this installation (shown to users in Plex's device list)."""
    cid = indexer.get_kv(conn, "plex_client_id")
    if not cid:
        cid = f"quotegifr-{uuid.uuid4()}"
        indexer.set_kv(conn, "plex_client_id", cid)
    return cid


# --- rate limiting -------------------------------------------------------------------

class RateLimiter:
    """Sliding-window limiter, in memory (single process)."""

    def __init__(self):
        self._hits: dict[tuple, collections.deque] = collections.defaultdict(collections.deque)
        self._lock = threading.Lock()

    def allow(self, key: tuple, limit: int, window_s: float) -> bool:
        now = time.monotonic()
        with self._lock:
            q = self._hits[key]
            while q and now - q[0] > window_s:
                q.popleft()
            if len(q) >= limit:
                return False
            q.append(now)
            return True


def limit_interactive(request: Request, user: dict) -> None:
    """Frame grabs and quick previews: cheap individually, but unbounded dragging adds up."""
    s: Settings = request.app.state.settings
    if user.get("is_admin"):
        return
    if not request.app.state.rate_limiter.allow(("interactive", user["plex_id"]), s.interactive_rate_per_min, 60):
        raise HTTPException(429, "slow down a little: too many previews in the last minute")


def check_render_quota(conn: sqlite3.Connection, settings: Settings, user: dict) -> None:
    if user.get("is_admin") or user.get("plex_id") is None:
        return
    n = conn.execute(
        "SELECT COUNT(*) FROM renders WHERE user_id = ? AND created_at > datetime('now', '-1 hour')",
        (user["plex_id"],),
    ).fetchone()[0]
    if n >= settings.render_rate_per_hour:
        raise HTTPException(429, f"you've made {n} clips in the last hour; the limit is {settings.render_rate_per_hour}")


# --- dependencies ------------------------------------------------------------------------

def _wants_json(request: Request) -> bool:
    p = request.url.path
    return p.startswith("/api/") or p.startswith("/p/")


def require_user(request: Request, conn: sqlite3.Connection = Depends(get_db),
                 settings: Settings = Depends(get_settings)) -> dict:
    if settings.dev_auth_bypass:
        user = {"plex_id": None, "username": "dev", "is_admin": True, "status": "approved", "pending": 0}
        request.state.user = user
        return user
    uid = request.session.get("uid")
    row = conn.execute("SELECT * FROM users WHERE plex_id = ?", (uid,)).fetchone() if uid else None
    if row is None:
        request.session.pop("uid", None)
        if _wants_json(request):
            raise HTTPException(401, "sign in required")
        nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        raise AuthRedirect("/login?next=" + quote(nxt, safe=""))
    if row["status"] != "approved":
        if _wants_json(request):
            raise HTTPException(403, "your account is not approved")
        raise AuthRedirect("/pending")
    user = dict(row)
    if access.needs_refresh(conn, user, settings.access_max_age_days):
        # What's shared with them is only known from a fresh sign-in (their token isn't kept).
        request.session.pop("uid", None)
        if _wants_json(request):
            raise HTTPException(401, "please sign in again")
        nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        raise AuthRedirect("/login?error=recheck&next=" + quote(nxt, safe=""))
    user["pending"] = (conn.execute("SELECT COUNT(*) FROM users WHERE status = 'pending'").fetchone()[0]
                       if row["is_admin"] else 0)
    request.state.user = user
    return user


def require_admin(user: dict = Depends(require_user)) -> dict:
    if not user.get("is_admin"):
        raise HTTPException(403, "admins only")
    return user


def _safe_next(nxt: str | None) -> str:
    if nxt and nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt:
        return nxt
    return "/"


def _templates(request: Request):
    return request.app.state.templates


# --- sign-in routes ----------------------------------------------------------------------

def plex_client_info(conn: sqlite3.Connection, settings: Settings) -> dict:
    """What the browser tells plex.tv about this app (shown in Plex's alerts and device list)."""
    host = urlsplit(settings.public_url).hostname or "QuoteGIFr"
    return {"client_id": client_id(conn), "product": "QuoteGIFr", "device_name": f"QuoteGIFr ({host})",
            "version": __version__}


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str | None = None, error: str | None = None,
               conn: sqlite3.Connection = Depends(get_db), settings: Settings = Depends(get_settings)):
    if request.session.get("uid") and not error:
        return RedirectResponse(_safe_next(next), 303)
    configured = bool(settings.plex_url and settings.plex_token.get_secret_value())
    request.session["login_nonce"] = secrets.token_urlsafe(16)
    return _templates(request).TemplateResponse(request, "login.html", {
        "next": _safe_next(next), "error": error, "configured": configured,
        "plex": plex_client_info(conn, settings) | {"forward": settings.public_url.rstrip("/") + "/auth/callback"},
    })


@router.get("/auth/callback", response_class=HTMLResponse)
def auth_callback_page(request: Request, conn: sqlite3.Connection = Depends(get_db),
                       settings: Settings = Depends(get_settings)):
    """Where app.plex.tv sends the browser back to; its script finishes the sign-in."""
    nonce = request.session.get("login_nonce")
    if not nonce:
        return RedirectResponse("/login", 303)
    return _templates(request).TemplateResponse(request, "auth_finish.html", {
        "nonce": nonce, "plex": plex_client_info(conn, settings),
    })


@router.post("/auth/token")
def auth_token(request: Request, token: str = Form(""), nonce: str = Form(""), next: str = Form("/"),
               conn: sqlite3.Connection = Depends(get_db), settings: Settings = Depends(get_settings)):
    """The browser hands over the Plex token it got from plex.tv for this sign-in."""
    expected = request.session.pop("login_nonce", None)
    if not expected or not secrets.compare_digest(nonce, expected):
        return RedirectResponse("/login?error=incomplete", 303)  # not from our own sign-in page
    nxt = _safe_next(next)
    token = token.strip()
    if not token or len(token) > 200:
        return RedirectResponse("/login?error=incomplete", 303)
    plextv: PlexTV = request.app.state.plextv_factory(client_id(conn))
    try:
        account = plextv.user(token)
        server: ServerInfo = request.app.state.server_info
        is_owner = account["id"] == server.owner_id()
        grants = None
        if not is_owner:
            server_token = plextv.server_token(token, server.machine_id())
            # Titles given to them one by one ("Grant access"), from the owner's share list.
            granted = plextv.granted_items(settings.plex_token.get_secret_value(), server.machine_id())
            one_by_one, more = access.item_grants(granted.get(account["id"], []))
            if server_token:
                # List the libraries as this user: Plex applies whatever was shared with them.
                plex = request.app.state.plex_as_user(server_token)
                try:
                    lib_grants, names = access.compute_grants(conn, plex)
                finally:
                    plex.close()
                grants = (lib_grants + one_by_one, access.summarize(names + more))
            elif one_by_one:
                grants = (one_by_one, access.summarize(more))
            elif settings.require_server_access:
                log.info("sign-in refused for %s: no access to this Plex server", account["username"])
                return RedirectResponse("/login?error=noaccess", 303)
            else:
                grants = ([("all", 0)], "everything (REQUIRE_SERVER_ACCESS is off)")
    except httpx.HTTPStatusError as e:
        if e.response.status_code in (401, 403):  # not a valid Plex token (expired, or made up)
            return RedirectResponse("/login?error=incomplete", 303)
        log.warning("plex.tv sign-in failed: %s", e)
        return RedirectResponse("/login?error=plex", 303)
    except httpx.HTTPError as e:
        log.warning("plex.tv sign-in failed: %s", e)
        return RedirectResponse("/login?error=plex", 303)
    # The user's tokens go out of scope here; they are never stored.

    with conn:
        conn.execute(
            "INSERT INTO users (plex_id, username, thumb, status, is_admin, last_login_at)"
            " VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)"
            " ON CONFLICT (plex_id) DO UPDATE SET username = excluded.username, thumb = excluded.thumb,"
            " last_login_at = CURRENT_TIMESTAMP"
            + (", status = 'approved', is_admin = 1" if is_owner else ""),
            (account["id"], account["username"], account["thumb"],
             "approved" if is_owner else "pending", 1 if is_owner else 0),
        )
    if grants is not None:
        access.store_grants(conn, account["id"], *grants)
        log.info("%s can see: %s", account["username"], grants[1])
    request.session.clear()
    request.session["uid"] = account["id"]
    status = conn.execute("SELECT status FROM users WHERE plex_id = ?", (account["id"],)).fetchone()[0]
    log.info("signed in: %s (%s)", account["username"], status)
    return RedirectResponse(nxt if status == "approved" else "/pending", 303)


@router.get("/pending", response_class=HTMLResponse)
def pending_page(request: Request, conn: sqlite3.Connection = Depends(get_db)):
    uid = request.session.get("uid")
    row = conn.execute("SELECT username, status FROM users WHERE plex_id = ?", (uid,)).fetchone() if uid else None
    if row is None:
        return RedirectResponse("/login", 303)
    if row["status"] == "approved":
        return RedirectResponse("/", 303)
    return _templates(request).TemplateResponse(request, "pending.html", {"u": row})


@router.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", 303)


# --- admin -----------------------------------------------------------------------------------

# Sortable admin tables: column key -> (label, SQL ORDER BY with {d} for the direction, default
# direction, hints shown for (asc, desc)). Clicking a header sorts by it; clicking again flips it.
A_Z, NEWEST = ("A–Z", "Z–A"), ("oldest first", "newest first")
USER_COLUMNS = {
    "user": ("User", "u.username COLLATE NOCASE {d}", "asc", A_Z),
    "status": ("Status", "CASE u.status WHEN 'pending' THEN 0 WHEN 'approved' THEN 1 ELSE 2 END {d}", "asc",
               ("approved first", "denied first")),
    "access": ("Can see", "CASE WHEN u.is_admin THEN '' ELSE COALESCE(u.access_summary, '~') END COLLATE NOCASE {d}",
               "asc", A_Z),
    "clips": ("Clips", "renders {d}", "desc", ("fewest first", "most first")),
    "login": ("Last sign-in", "u.last_login_at {d}", "desc", NEWEST),
}
CLIP_COLUMNS = {
    "clip": ("Clip", "COALESCE(m.show_title, m.title) COLLATE NOCASE {d}, m.season {d}, m.episode {d}", "asc", A_Z),
    "by": ("By", "u.username COLLATE NOCASE {d}", "asc", A_Z),
    "size": ("Size", "r.bytes {d}", "desc", ("smallest first", "largest first")),
    "views": ("Views", "r.hit_count {d}", "desc", ("fewest first", "most first")),
    "where": ("Where", "CASE WHEN r.published_url IS NOT NULL THEN 0 WHEN r.r2_evicted_at IS NOT NULL THEN 1"
              " WHEN r.status = 'done' THEN 2 ELSE 3 END {d}", "asc", ("R2 first", "local first")),
    "made": ("Made", "r.created_at {d}", "desc", NEWEST),
}
CLIPS_SHOWN = 50


def _sort_choice(columns: dict, key: str | None, direction: str | None, default: str) -> tuple[str, str]:
    key = key if key in columns else default
    direction = direction if direction in ("asc", "desc") else columns[key][2]
    return key, direction


def _sort_headers(columns: dict, current: tuple[str, str], prefix: str, other: dict[str, str]) -> list[dict]:
    """Header links for one table; `other` keeps the other table's sort in the URL."""
    out = []
    for key, (label, _sql, default, hints) in columns.items():
        active = key == current[0]
        direction = ("desc" if current[1] == "asc" else "asc") if active else default
        params = dict(other) | {f"{prefix}sort": key, f"{prefix}dir": direction}
        out.append({"label": label, "active": active,
                    "href": "/admin?" + "&".join(f"{k}={v}" for k, v in params.items()),
                    "arrow": ("▲" if current[1] == "asc" else "▼") if active else "",
                    "hint": hints[current[1] == "desc"] if active else ""})
    return out


def _sort_options(columns: dict, current: tuple[str, str], prefix: str, other: dict[str, str]) -> list[dict]:
    """Every column in both directions, for the "Sort by" dropdown shown on phones."""
    out = []
    for key, (label, _sql, default, hints) in columns.items():
        for direction in (default, "desc" if default == "asc" else "asc"):
            params = dict(other) | {f"{prefix}sort": key, f"{prefix}dir": direction}
            out.append({"label": f"{label}, {hints[direction == 'desc']}", "selected": (key, direction) == current,
                        "href": "/admin?" + "&".join(f"{k}={v}" for k, v in params.items())})
    return out


@router.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request, admin: dict = Depends(require_admin), conn: sqlite3.Connection = Depends(get_db),
               usort: str | None = None, udir: str | None = None, csort: str | None = None, cdir: str | None = None):
    us = _sort_choice(USER_COLUMNS, usort, udir, "status")
    cs = _sort_choice(CLIP_COLUMNS, csort, cdir, "made")
    user_order = USER_COLUMNS[us[0]][1].format(d=us[1].upper())
    users = conn.execute(
        "SELECT u.*, (SELECT COUNT(*) FROM renders r WHERE r.user_id = u.plex_id) AS renders"
        f" FROM users u ORDER BY {user_order}, u.username COLLATE NOCASE"
    ).fetchall()
    stats = indexer.library_stats(conn)
    settings: Settings = request.app.state.settings
    clips = conn.execute(
        "SELECT r.id, r.status, r.bytes, r.created_at, r.published_url, r.publish_error, r.r2_evicted_at,"
        " r.hit_count, r.last_hit_at,"
        " json_extract(r.recipe_json, '$.fmt') AS fmt, u.username, m.kind, m.title, m.year, m.show_title,"
        " m.season, m.episode FROM renders r LEFT JOIN users u ON u.plex_id = r.user_id"
        " LEFT JOIN media m ON m.rating_key = r.media_key"
        f" ORDER BY {CLIP_COLUMNS[cs[0]][1].format(d=cs[1].upper())}, r.created_at DESC LIMIT ?", (CLIPS_SHOWN,)
    ).fetchall()
    clip_total = conn.execute("SELECT COUNT(*) FROM renders").fetchone()[0]
    clips = [dict(c, label=catalog.label(c) if c["kind"] else "(no longer in library)") for c in clips]
    r2 = publish.usage(conn) | {"enabled": settings.r2_enabled, "max_bytes": settings.r2_max_gb * 1e9,
                                "base": settings.r2_public_base_url}
    return _templates(request).TemplateResponse(request, "admin.html", {
        "users": users, "me": admin, "stats": stats, "clips": clips, "r2": r2,
        "owner_id": _owner_id_or_none(request), "clip_total": clip_total, "clips_shown": CLIPS_SHOWN,
        "user_headers": _sort_headers(USER_COLUMNS, us, "u", {"csort": cs[0], "cdir": cs[1]}),
        "clip_headers": _sort_headers(CLIP_COLUMNS, cs, "c", {"usort": us[0], "udir": us[1]}),
        "user_sort_options": _sort_options(USER_COLUMNS, us, "u", {"csort": cs[0], "cdir": cs[1]}),
        "clip_sort_options": _sort_options(CLIP_COLUMNS, cs, "c", {"usort": us[0], "udir": us[1]}),
        "back": f"/admin?usort={us[0]}&udir={us[1]}&csort={cs[0]}&cdir={cs[1]}",
    })


def _admin_back(back: str) -> str:
    """Where an admin button returns to: the same /admin view (sort included), without an anchor,
    so the page doesn't jump. Anything else falls back to /admin."""
    if back.startswith("/admin") and not back.startswith("//") and "\\" not in back and "#" not in back:
        return back
    return "/admin"


@router.post("/admin/clips/{rid}/delete")
def admin_delete_clip(request: Request, rid: str, admin: dict = Depends(require_admin),
                      conn: sqlite3.Connection = Depends(get_db), back: str = Form("/admin")):
    try:
        found = publish.delete_render(conn, request.app.state.settings, request.app.state.render_queue.publisher, rid)
    except publish.PublishError as e:
        raise HTTPException(502, str(e))
    if not found:
        raise HTTPException(404, "no such clip")
    log.info("admin %s: deleted clip %s", admin.get("username"), rid)
    return RedirectResponse(_admin_back(back), 303)


def _owner_id_or_none(request: Request) -> int | None:
    try:
        return request.app.state.server_info.owner_id()
    except Exception:  # noqa: BLE001 - only used to protect the owner row in the UI
        return None


ACTIONS = {
    "approve": "UPDATE users SET status = 'approved' WHERE plex_id = ?",
    "deny": "UPDATE users SET status = 'denied', is_admin = 0 WHERE plex_id = ?",
    "make_admin": "UPDATE users SET is_admin = 1 WHERE plex_id = ? AND status = 'approved'",
    "drop_admin": "UPDATE users SET is_admin = 0 WHERE plex_id = ?",
    "remove": "DELETE FROM users WHERE plex_id = ?",
}


@router.post("/admin/users/{plex_id}")
def admin_action(request: Request, plex_id: int, action: str = Form(...), admin: dict = Depends(require_admin),
                 conn: sqlite3.Connection = Depends(get_db), back: str = Form("/admin")):
    if action not in ACTIONS:
        raise HTTPException(422, "unknown action")
    if plex_id == admin.get("plex_id") or plex_id == _owner_id_or_none(request):
        raise HTTPException(422, "you can't change your own account or the server owner's")
    with conn:
        conn.execute(ACTIONS[action], (plex_id,))
    log.info("admin %s: %s user %s", admin.get("username"), action, plex_id)
    return RedirectResponse(_admin_back(back), 303)
