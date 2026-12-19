import re
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from quotegifr import db
from quotegifr.config import Settings
from quotegifr.main import create_app

OWNER, FRIEND, STRANGER = 1, 2, 3
ACCOUNTS = {"tok-owner": (OWNER, "owner"), "tok-friend": (FRIEND, "friend"), "tok-stranger": (STRANGER, "stranger")}


class FakePlexTV:
    """Each test client 'signs in' as whoever FakePlexTV.next_token says."""
    next_token = None

    def __init__(self, cid):
        self.cid = cid

    def create_pin(self):
        return {"id": 42, "code": "abcd"}

    def auth_url(self, code, forward):
        return f"https://app.plex.tv/auth#?code={code}&forwardUrl={forward}"

    def check_pin(self, pin_id):
        return FakePlexTV.next_token

    def user(self, token):
        uid, name = ACCOUNTS[token]
        return {"id": uid, "username": name, "thumb": None}

    def server_token(self, token, machine_id):
        assert machine_id == "MACHINE"
        return {"tok-owner": "srv-owner", "tok-friend": "srv-friend", "tok-pal": "srv-pal",
                "tok-grantee": "srv-grantee"}.get(token)

    def granted_items(self, owner_token, machine_id):
        assert owner_token == "admin-token" and machine_id == "MACHINE"
        return {uid: list(items) for uid, items in GRANTED.items()}


# Titles given one by one with Plex's "Grant access", per plex.tv user id (see test_access.py).
GRANTED: dict[int, list[dict]] = {}


# What each user's server token can see: section id -> top-level items (ratingKey, title).
SHARES = {
    "srv-friend": {2: [(100, "Teen Wolf")]},                       # one show out of the TV library
    "srv-pal": {1: [(1, "Robot Movie"), (2, "Secret Movie")], 2: [(100, "Teen Wolf")]},  # all movies
}
SECTIONS = {1: {"key": "1", "type": "movie", "title": "Movies"}, 2: {"key": "2", "type": "show", "title": "TV"}}


class FakePlexServer:
    """The Plex server as seen with one user's own token."""

    def __init__(self, token):
        self.shares = SHARES.get(token, {})

    def sections(self):
        return [SECTIONS[s] for s in self.shares]

    def list_items(self, section_id, section_type, top_level=False):
        assert top_level
        return [{"ratingKey": str(k), "title": t} for k, t in self.shares.get(section_id, [])]

    def close(self):
        pass


class FakeServer:
    def machine_id(self):
        return "MACHINE"

    def owner_id(self):
        return OWNER


@pytest.fixture
def app(tmp_path):
    s = Settings(config_dir=tmp_path / "c", cache_dir=tmp_path / "cache", tmp_dir=tmp_path / "t",
                 plex_url="http://plex.invalid", plex_token="admin-token", sync_interval_min=0,
                 hwaccel="none", public_url="http://testserver", render_rate_per_hour=1)
    a = create_app(s)
    a.state.plextv_factory = FakePlexTV
    a.state.plex_as_user = FakePlexServer
    a.state.server_info = FakeServer()
    return a


def sign_in(client, token, nxt="/"):
    """What the browser does: sign-in page, plex.tv (in the browser), back to /auth/callback, post the token."""
    page = client.get("/login?next=" + nxt, follow_redirects=False)
    if page.status_code == 303:  # already signed in: start over, as the "sign in again" path does
        client.cookies.clear()
        page = client.get("/login?next=" + nxt)
    assert 'data-action="plex-login"' in page.text
    finish = client.get("/auth/callback")
    nonce = re.search(r'name="nonce" value="([^"]+)"', finish.text).group(1)
    return client.post("/auth/token", data={"token": token, "nonce": nonce, "next": nxt}, follow_redirects=False)


def test_anonymous_is_sent_to_login(app):
    with TestClient(app) as c:
        r = c.get("/?q=hello", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login?next=%2F%3Fq%3Dhello"
        assert c.get("/api/titles?q=ab").status_code == 401
        assert "Sign in with Plex" in c.get("/login").text
        assert c.get("/healthz").status_code in (200, 503)  # public


def test_owner_becomes_admin_and_lands_on_next(app):
    with TestClient(app) as c:
        r = sign_in(c, "tok-owner", nxt="/?q=hi")
        assert r.headers["location"] == "/?q=hi"
        page = c.get("/")
        assert page.status_code == 200 and "owner" in page.text and 'href="/admin"' in page.text
        assert c.get("/admin").status_code == 200


def test_friend_waits_for_approval_then_gets_in(app):
    with TestClient(app) as owner, TestClient(app) as friend:
        sign_in(owner, "tok-owner")
        r = sign_in(friend, "tok-friend")
        assert r.headers["location"] == "/pending"
        assert friend.get("/", follow_redirects=False).headers["location"] == "/pending"
        assert friend.get("/api/titles?q=ab").status_code == 403
        assert "waiting" in friend.get("/pending").text
        assert friend.get("/admin", follow_redirects=False).status_code in (303, 403)

        admin_page = owner.get("/admin").text
        assert "friend" in admin_page and 'class="badge" title="pending requests">1<' in owner.get("/").text
        owner.post(f"/admin/users/{FRIEND}", data={"action": "approve"})
        assert friend.get("/").status_code == 200
        assert friend.get("/admin").status_code == 403  # approved but not admin

        owner.post(f"/admin/users/{FRIEND}", data={"action": "deny"})
        assert friend.get("/", follow_redirects=False).headers["location"] == "/pending"
        assert "No access" in friend.get("/pending").text


def test_account_without_server_access_is_refused(app, tmp_path):
    with TestClient(app) as c:
        r = sign_in(c, "tok-stranger")
        assert r.headers["location"] == "/login?error=noaccess"
        assert "doesn't have access" in c.get("/login?error=noaccess").text
    conn = db.connect(app.state.settings.db_path)
    assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0


def test_admin_cannot_change_owner_or_self(app):
    with TestClient(app) as owner:
        sign_in(owner, "tok-owner")
        assert owner.post(f"/admin/users/{OWNER}", data={"action": "deny"}).status_code == 422
        assert owner.post("/admin/users/99", data={"action": "explode"}).status_code == 422


def test_cross_site_post_is_refused(app):
    with TestClient(app) as owner:
        sign_in(owner, "tok-owner")
        r = owner.post(f"/admin/users/{FRIEND}", data={"action": "approve"},
                       headers={"Origin": "https://evil.example"})
        assert r.status_code == 403
        r = owner.post("/logout", headers={"Origin": "http://testserver"}, follow_redirects=False)
        assert r.status_code == 303


def test_render_quota_applies_to_non_admins(app):
    with TestClient(app) as owner, TestClient(app) as friend:
        sign_in(owner, "tok-owner")
        sign_in(friend, "tok-friend")
        owner.post(f"/admin/users/{FRIEND}", data={"action": "approve"})
        conn = db.connect(app.state.settings.db_path)
        with conn:
            conn.execute("INSERT INTO media (rating_key, kind, title, show_key, show_title, library_id, playable)"
                         " VALUES (1, 'episode', 'Pilot', 100, 'Teen Wolf', 2, 1)")
            conn.execute("INSERT INTO renders (id, user_id, media_key, start_ms, end_ms, recipe_json)"
                         " VALUES ('a' || hex(randomblob(15)), ?, 1, 0, 1000, '{}')", (FRIEND,))
        r = friend.post("/api/renders", json={"media_key": 1, "start_idx": 0, "end_idx": 0})
        assert r.status_code == 429 and "limit is 1" in r.json()["detail"]


def test_next_parameter_cannot_redirect_offsite(app):
    with TestClient(app) as c:
        r = sign_in(c, "tok-owner", nxt="//evil.example/x")
        assert r.headers["location"] == "/"


def test_logout_and_session_removal(app):
    with TestClient(app) as owner, TestClient(app) as friend:
        sign_in(owner, "tok-owner")
        sign_in(friend, "tok-friend")
        owner.post(f"/admin/users/{FRIEND}", data={"action": "approve"})
        owner.post(f"/admin/users/{FRIEND}", data={"action": "remove"})
        assert friend.get("/", follow_redirects=False).headers["location"].startswith("/login")
        owner.post("/logout")
        assert owner.get("/", follow_redirects=False).headers["location"].startswith("/login")


def test_browser_sign_in_page_and_token_checks(app):
    with TestClient(app) as c:
        page = c.get("/login?next=/x").text
        assert '&#34;device_name&#34;: &#34;QuoteGIFr (testserver)&#34;' in page or "QuoteGIFr (testserver)" in page
        assert "http://testserver/auth/callback" in page and "/auth/start" not in page
        # the token must come with the one-time value from this browser's own sign-in page
        r = c.post("/auth/token", data={"token": "tok-owner", "nonce": "forged", "next": "/"}, follow_redirects=False)
        assert r.headers["location"] == "/login?error=incomplete"
        # ...and that value works once only
        c.get("/login")
        nonce = re.search(r'name="nonce" value="([^"]+)"', c.get("/auth/callback").text).group(1)
        assert c.post("/auth/token", data={"token": "tok-owner", "nonce": nonce}, follow_redirects=False).headers["location"] == "/"
        c.post("/logout")
        r = c.post("/auth/token", data={"token": "tok-owner", "nonce": nonce}, follow_redirects=False)
        assert r.headers["location"] == "/login?error=incomplete"
        # without a sign-in in progress, the callback page sends people back to /login
        assert c.get("/auth/callback", follow_redirects=False).headers["location"] == "/login"


def test_rejected_token_is_an_incomplete_sign_in(app):
    import httpx

    class Rejecting(FakePlexTV):
        def user(self, token):
            raise httpx.HTTPStatusError("401", request=httpx.Request("GET", "https://plex.tv/api/v2/user"),
                                        response=httpx.Response(401))
    app.state.plextv_factory = Rejecting
    with TestClient(app) as c:
        assert sign_in(c, "tok-friend").headers["location"] == "/login?error=incomplete"
