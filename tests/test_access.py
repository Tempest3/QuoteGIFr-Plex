"""Per-user content limits: a user only sees what the Plex server shares with them."""

import pytest
from fastapi.testclient import TestClient

from quotegifr import db, index, subs
from quotegifr.config import Settings
from quotegifr.main import create_app
from test_auth import FRIEND, FakePlexServer, FakePlexTV, FakeServer, sign_in

PAL = 4


@pytest.fixture
def app(tmp_path):
    s = Settings(config_dir=tmp_path / "c", cache_dir=tmp_path / "cache", tmp_dir=tmp_path / "t",
                 plex_url="http://plex.invalid", plex_token="admin-token", sync_interval_min=0,
                 hwaccel="none", public_url="http://testserver")
    a = create_app(s)
    a.state.plextv_factory = FakePlexTV
    a.state.plex_as_user = FakePlexServer
    a.state.server_info = FakeServer()
    s.ensure_dirs()
    c = db.connect(s.db_path)
    db.migrate(c)
    with c:
        # library 1 = Movies, library 2 = TV
        for key, title in ((1, "Robot Movie"), (2, "Secret Movie")):
            c.execute("INSERT INTO media (rating_key, kind, title, year, library_id, playable, sub_status)"
                      " VALUES (?, 'movie', ?, 1984, 1, 1, 'indexed')", (key, title))
        for key, show, title, ep in ((10, 100, "Teen Wolf", 1), (11, 100, "Teen Wolf", 2), (20, 200, "Other Show", 1)):
            c.execute("INSERT INTO media (rating_key, kind, title, show_key, show_title, season, episode, season_key,"
                      " library_id, playable, sub_status) VALUES (?, 'episode', ?, ?, ?, 1, ?, ?, 2, 1, 'indexed')",
                      (key, f"Ep {ep}", show, title, ep, show + 1))
    for key in (1, 2, 10, 11, 20):
        index.replace_lines(c, key, [subs.Line(0, 1000, 2000, f"wolfsbane is everywhere in title {key}")])
    c.close()
    import test_auth
    test_auth.ACCOUNTS["tok-pal"] = (PAL, "pal")
    return a


def _approve(app, *uids):
    c = db.connect(app.state.settings.db_path)
    with c:
        for uid in uids:
            c.execute("UPDATE users SET status = 'approved' WHERE plex_id = ?", (uid,))
    return c


def test_one_show_share_sees_only_that_show(app):
    with TestClient(app) as owner, TestClient(app) as friend:
        sign_in(owner, "tok-owner")
        sign_in(friend, "tok-friend")
        conn = _approve(app, FRIEND)

        # browse and search
        shows = friend.get("/?tab=shows").text
        assert "Teen Wolf" in shows and "Other Show" not in shows
        movies = friend.get("/?tab=movies").text
        assert "Robot Movie" not in movies and "Secret Movie" not in movies
        found = friend.get("/?show=100&q=wolfsbane").text
        assert "everywhere in title 10" in found and "title 20" not in found
        home = friend.get("/?q=wolfsbane").text  # no title picked: posters of what they can see
        assert "Teen Wolf" in home and "Other Show" not in home and "Robot Movie" not in home
        assert [r["title"] for r in friend.get("/api/titles?q=ol").json()["results"]] == ["Teen Wolf"]
        assert friend.get("/api/titles?q=show").json()["results"] == []
        assert friend.get("/api/titles?q=movie").json()["results"] == []
        assert len(owner.get("/api/titles?q=movie").json()["results"]) == 2
        # a scope they can't see falls back to their own titles
        assert "Other Show" not in friend.get("/?show=200&q=wolfsbane").text

        # every way at a hidden title says "not found"
        for url in ("/clip/20/0", "/api/media/20/lines?start=0&end=1", "/api/media/20/frame?t=0",
                    "/api/media/20/video-notes", "/api/shows/200/seasons", "/api/shows/200/seasons/1/episodes",
                    "/art/200/poster.jpg", "/art/201/poster.jpg", "/art/1/poster.jpg"):
            assert friend.get(url).status_code == 404, url
        for url in ("/api/renders", "/api/previews"):
            assert friend.post(url, json={"media_key": 20, "start_idx": 0, "end_idx": 0}).status_code == 404, url
        # ...while their own show works
        assert friend.get("/clip/10/0").status_code == 200
        assert friend.get("/api/shows/100/seasons").json()["seasons"][0]["episodes"] == 2
        assert friend.get("/api/media/11/lines?start=0&end=1").status_code == 200

        # the owner sees everything, and /admin shows what the friend can see
        assert "Other Show" in owner.get("/?tab=shows").text
        assert owner.get("/clip/20/0").status_code == 200
        assert "Teen Wolf" in owner.get("/admin").text
        assert [tuple(r) for r in conn.execute("SELECT kind, key FROM user_access WHERE plex_id = ?", (FRIEND,))] \
            == [("show", 100)]


def test_whole_library_share_is_a_section_grant(app):
    with TestClient(app) as pal:
        sign_in(pal, "tok-pal")
        conn = _approve(app, PAL)
        grants = sorted(tuple(r) for r in conn.execute("SELECT kind, key FROM user_access WHERE plex_id = ?", (PAL,)))
        assert grants == [("section", 1), ("show", 100)]
        summary = conn.execute("SELECT access_summary FROM users WHERE plex_id = ?", (PAL,)).fetchone()[0]
        assert summary == "all of Movies, Teen Wolf"
        # a movie added to the library later is visible without signing in again
        with conn:
            conn.execute("INSERT INTO media (rating_key, kind, title, year, library_id, playable)"
                         " VALUES (3, 'movie', 'Brand New Movie', 2026, 1, 1)")
        assert "Brand New Movie" in pal.get("/?tab=movies").text
        assert pal.get("/clip/20/0").status_code == 404


def test_stale_or_missing_grants_ask_for_a_new_sign_in(app):
    with TestClient(app) as friend:
        sign_in(friend, "tok-friend")
        conn = _approve(app, FRIEND)
        assert friend.get("/").status_code == 200
        with conn:
            conn.execute("UPDATE users SET access_checked_at = datetime('now', '-8 days') WHERE plex_id = ?", (FRIEND,))
        r = friend.get("/?tab=shows", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/login?error=recheck&next=")
        assert "sign in again" in friend.get("/login?error=recheck").text
        assert friend.get("/api/titles?q=wolf").status_code == 401

        # signing in again refreshes them (and picks up a changed share)
        import test_auth
        test_auth.SHARES["srv-friend"] = {2: [(100, "Teen Wolf"), (200, "Other Show")]}
        try:
            sign_in(friend, "tok-friend")
            assert "Other Show" in friend.get("/?tab=shows").text
        finally:
            test_auth.SHARES["srv-friend"] = {2: [(100, "Teen Wolf")]}

        # users from before this feature (never checked) are asked too
        with conn:
            conn.execute("UPDATE users SET access_checked_at = NULL WHERE plex_id = ?", (FRIEND,))
        assert friend.get("/", follow_redirects=False).headers["location"].startswith("/login?error=recheck")


def test_admins_are_not_limited(app):
    with TestClient(app) as owner, TestClient(app) as friend:
        sign_in(owner, "tok-owner")
        sign_in(friend, "tok-friend")
        _approve(app, FRIEND)
        owner.post(f"/admin/users/{FRIEND}", data={"action": "make_admin"})
        assert "Other Show" in friend.get("/?tab=shows").text
        assert "everything (admin)" in owner.get("/admin").text


GRANTEE, OUTSIDER = 5, 6


def test_grant_access_titles_are_added(app):
    """Like the real server: a "Grant access" user's own token lists no libraries at all, and
    their titles only appear in the owner's share list on plex.tv."""
    import test_auth
    test_auth.ACCOUNTS["tok-grantee"] = (GRANTEE, "grantee")
    test_auth.ACCOUNTS["tok-outsider"] = (OUTSIDER, "outsider")
    test_auth.GRANTED.update({
        GRANTEE: [{"type": "show", "key": 100, "title": "Teen Wolf"},
                  {"type": "movie", "key": 2, "title": "Secret Movie"},
                  {"type": "season", "key": 201, "title": "Season 1"}],   # not supported: left out
        OUTSIDER: [{"type": "movie", "key": 1, "title": "Robot Movie"}],  # server not in their resources
    })
    try:
        with TestClient(app) as grantee, TestClient(app) as outsider, TestClient(app) as owner:
            assert sign_in(grantee, "tok-grantee").headers["location"] == "/pending"
            assert sign_in(outsider, "tok-outsider").headers["location"] == "/pending"
            conn = _approve(app, GRANTEE, OUTSIDER)
            shows, movies = grantee.get("/?tab=shows").text, grantee.get("/?tab=movies").text
            assert "Teen Wolf" in shows and "Other Show" not in shows
            assert "Secret Movie" in movies and "Robot Movie" not in movies
            assert grantee.get("/clip/20/0").status_code == 404  # season grant not widened to Other Show
            assert grantee.get("/clip/2/0").status_code == 200
            assert "Robot Movie" in outsider.get("/?tab=movies").text
            sign_in(owner, "tok-owner")
            admin = owner.get("/admin").text
            assert "Secret Movie, Teen Wolf" in admin and "Robot Movie" in admin
            assert admin.count(" UTC</span>") >= 2 and "as of 20" in admin  # check time shown, no hover needed
            assert sorted(tuple(r) for r in conn.execute(
                "SELECT kind, key FROM user_access WHERE plex_id = ?", (GRANTEE,))) == [("movie", 2), ("show", 100)]
    finally:
        test_auth.GRANTED.clear()


def test_migration_008_rechecks_users_stored_as_seeing_nothing(tmp_path):
    from quotegifr import db
    conn = db.connect(tmp_path / "q.db")
    db.migrate(conn)
    with conn:
        conn.execute("INSERT INTO users (plex_id, username, status, access_checked_at, access_summary)"
                     " VALUES (1, 'grantee', 'approved', CURRENT_TIMESTAMP, 'nothing'),"
                     " (2, 'friend', 'approved', CURRENT_TIMESTAMP, 'Movies, TV Shows')")
    import pathlib
    import quotegifr
    sql = pathlib.Path(quotegifr.__file__).parent / "migrations" / "008_recheck_nothing.sql"
    conn.executescript(sql.read_text())  # as a database from before 008 gets it
    rows = dict(conn.execute("SELECT username, access_checked_at IS NULL FROM users").fetchall())
    assert rows == {"grantee": 1, "friend": 0}


def test_browse_tabs_only_offer_what_the_user_has(app, monkeypatch):
    import test_auth
    test_auth.ACCOUNTS["tok-nobody"] = (77, "nobody")
    orig = test_auth.FakePlexTV.server_token
    monkeypatch.setattr(test_auth.FakePlexTV, "server_token",
                        lambda self, t, m: "srv-nobody" if t == "tok-nobody" else orig(self, t, m))
    with TestClient(app) as owner, TestClient(app) as friend, TestClient(app) as nobody:
        sign_in(owner, "tok-owner")
        sign_in(friend, "tok-friend")   # Teen Wolf only
        sign_in(nobody, "tok-nobody")   # shared nothing
        _approve(app, FRIEND, 77)
        page = owner.get("/").text
        assert 'href="/?tab=movies"' in page and 'href="/?tab=shows"' in page
        for url in ("/", "/?tab=movies"):  # no Movies: opens on TV shows, which is a heading, not a button
            page = friend.get(url).text
            assert '<span class="tab-only">TV shows</span>' in page and "Teen Wolf" in page
            assert "tab=movies" not in page and "tab=shows" not in page and ">Movies<" not in page
        page = nobody.get("/").text
        assert "tab=" not in page and "tab-only" not in page and "shared with you yet" in page
        assert "everywhere in title" not in nobody.get("/?q=wolfsbane").text  # search works, finds nothing
