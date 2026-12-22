import re
import datetime as dt
import time

import httpx
from fastapi.testclient import TestClient

from quotegifr import db, publish
from quotegifr.publish import R2Publisher, sign_v4
from test_app import _app, _seed


def test_sigv4_matches_aws_example():
    # "GET Object" example from the AWS SigV4 for S3 documentation.
    h = sign_v4("GET", "examplebucket.s3.amazonaws.com", "/test.txt", {"Range": "bytes=0-9"},
                "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
                "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
                dt.datetime(2013, 5, 24, tzinfo=dt.timezone.utc), region="us-east-1")
    assert h["authorization"].endswith("Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41")
    assert "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date," in h["authorization"]


class FakeR2:
    """In-memory stand-in for the R2 S3 endpoint."""

    def __init__(self, fail=False):
        self.objects, self.fail = {}, fail

    def __call__(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=AK/")
        key = req.url.path.split("/", 2)[2]
        if self.fail:
            return httpx.Response(403, text="<Error><Code>AccessDenied</Code></Error>")
        if req.method == "PUT":
            self.objects[key] = (req.content, dict(req.headers))
            return httpx.Response(200)
        if req.method == "DELETE":
            self.objects.pop(key, None)
            return httpx.Response(204)
        return httpx.Response(200 if key in self.objects else 404)


def _publisher(fake):
    return R2Publisher("acct", "AK", "SK", "bucket", "https://gifs.example.com/",
                       http=httpx.Client(transport=httpx.MockTransport(fake)))


def _done_render(s, rid="a" * 32, size=1000):
    c = db.connect(s.db_path)
    with c:
        c.execute("INSERT INTO renders (id, media_key, start_ms, end_ms, recipe_json, status, bytes)"
                  " VALUES (?, 1, 0, 1000, '{\"fmt\": \"gif\", \"captions\": []}', 'done', ?)", (rid, size))
    (s.renders_dir / f"{rid}.gif").write_bytes(b"G" * size)
    return c, rid


def test_publish_retry_cap_and_delete(tmp_path):
    _, s = _app(tmp_path, r2_max_gb=0.000002)  # 2 KB cap
    _seed(s)
    fake = FakeR2(fail=True)
    pub = _publisher(fake)
    c, rid = _done_render(s)

    assert publish.publish_render(c, s, pub, rid) is None
    row = c.execute("SELECT * FROM renders WHERE id = ?", (rid,)).fetchone()
    assert row["published_url"] is None and "AccessDenied" in row["publish_error"] and row["publish_attempts"] == 1

    fake.fail = False
    assert publish.retry_pending(c, s, pub) == 1
    row = c.execute("SELECT * FROM renders WHERE id = ?", (rid,)).fetchone()
    assert row["published_url"] == f"https://gifs.example.com/g/{rid}.gif" and row["publish_error"] is None
    body, headers = fake.objects[f"g/{rid}.gif"]
    assert body == b"G" * 1000 and headers["content-type"] == "image/gif"
    assert headers["cache-control"] == "public, max-age=31536000, immutable"
    assert publish.usage(c) == {"count": 1, "bytes": 1000}

    _, big = _done_render(s, "f" * 32, size=2500)  # bigger than the whole 2 KB cap
    assert publish.publish_render(c, s, pub, big) is None
    assert "cap" in c.execute("SELECT publish_error FROM renders WHERE id = ?", (big,)).fetchone()[0]
    assert f"g/{rid}.gif" in fake.objects  # nothing was evicted for it

    assert publish.delete_render(c, s, pub, rid)
    assert fake.objects == {} and not (s.renders_dir / f"{rid}.gif").exists()
    assert c.execute("SELECT COUNT(*) FROM renders WHERE id = ?", (rid,)).fetchone()[0] == 0


def test_full_r2_evicts_longest_unaccessed(tmp_path):
    _, s = _app(tmp_path, r2_max_gb=0.000003)  # 3 KB cap
    _seed(s)
    fake = FakeR2()
    pub = _publisher(fake)
    c, a = _done_render(s, "a" * 32)
    _, b = _done_render(s, "b" * 32)
    _, d = _done_render(s, "d" * 32)
    # a: made long ago but accessed recently. b: made last week, never accessed. d: accessed a month ago.
    for rid, made, hit in ((a, "2026-09-01", "2026-12-17"), (b, "2026-12-12", None), (d, "2026-10-01", "2026-11-19")):
        assert publish.publish_render(c, s, pub, rid)
        with c:
            c.execute("UPDATE renders SET created_at = ?, last_hit_at = ? WHERE id = ?", (made, hit, rid))
    _, e = _done_render(s, "e" * 32, size=1500)  # needs two clips' worth of room: d, then b go

    assert publish.publish_render(c, s, pub, e)
    assert sorted(fake.objects) == [f"g/{a}.gif", f"g/{e}.gif"]
    rows = {r["id"]: r for r in c.execute("SELECT * FROM renders")}
    assert rows[b]["published_url"] is None and rows[b]["r2_evicted_at"] and rows[d]["r2_evicted_at"]
    assert rows[a]["r2_evicted_at"] is None and publish.usage(c)["bytes"] == 2500
    # evicted clips aren't pushed straight back by the retry loop (that would just evict others)
    assert publish.retry_pending(c, s, pub) == 0


def test_evicted_clip_comes_back_when_opened(tmp_path):
    app, s = _app(tmp_path, dev_auth_bypass=True, r2_max_gb=0.000003)
    _seed(s)
    fake = FakeR2()
    c, rid = _done_render(s)
    with c:
        c.execute("UPDATE renders SET r2_evicted_at = CURRENT_TIMESTAMP WHERE id = ?", (rid,))
    with TestClient(app) as client:
        q = app.state.render_queue
        q.publisher = _publisher(fake)
        # still in the local cache: served from here and uploaded again in the background
        assert client.get(f"/r/{rid}.gif").status_code == 200
        # The upload runs in the background; wait for its database update, not just the file.
        for _ in range(200):
            row = c.execute("SELECT * FROM renders WHERE id = ?", (rid,)).fetchone()
            if row["published_url"]:
                break
            time.sleep(0.05)
        assert row["published_url"] == f"https://gifs.example.com/g/{rid}.gif" and row["r2_evicted_at"] is None
        assert row["hit_count"] == 1 and row["last_hit_at"]

        # gone from both: opening it re-renders from the stored recipe
        with c:
            c.execute("UPDATE renders SET published_url = NULL, r2_evicted_at = CURRENT_TIMESTAMP WHERE id = ?", (rid,))
        (s.renders_dir / f"{rid}.gif").unlink()
        submitted = []
        q.submit = lambda r: submitted.append(r)
        assert client.get(f"/api/renders/{rid}").json()["status"] == "queued"
        assert submitted == [rid]


def test_published_clip_redirects_and_survives_eviction(tmp_path):
    app, s = _app(tmp_path, dev_auth_bypass=True)
    _seed(s)
    c, rid = _done_render(s)
    with c:
        c.execute("UPDATE renders SET published_url = ? WHERE id = ?", (f"https://gifs.example.com/g/{rid}.gif", rid))
    (s.renders_dir / f"{rid}.gif").unlink()  # evicted from the local cache
    with TestClient(app) as client:
        r = client.get(f"/r/{rid}.gif", follow_redirects=False)
        assert r.status_code == 302 and r.headers["location"] == f"https://gifs.example.com/g/{rid}.gif"
        st = client.get(f"/api/renders/{rid}").json()
        assert st["status"] == "done" and st["file"].startswith("https://gifs.example.com/")
        page = client.get(f"/r/{rid}").text
        assert f'og:image" content="https://gifs.example.com/g/{rid}.gif"' in page
        assert f'id="file-link" type="text" readonly value="https://gifs.example.com/g/{rid}.gif"' in page
        assert st["link"] == f"https://gifs.example.com/g/{rid}.gif"
        assert f'href="/r/{rid}.gif?download=1&amp;from=page"' in page
        assert not (s.renders_dir / f"{rid}.gif").exists()  # no pointless re-render
        assert "1 clip," in client.get("/admin").text or "R2 publishing is off" in client.get("/admin").text


def test_local_download_and_admin_delete(tmp_path):
    app, s = _app(tmp_path, dev_auth_bypass=True)
    _seed(s)
    c, rid = _done_render(s)
    with TestClient(app) as client:
        r = client.get(f"/r/{rid}.gif?download=1")
        assert r.status_code == 200 and 'attachment; filename="quotegifr-aaaaaaaa.gif"' in r.headers["content-disposition"]
        assert "immutable" not in client.get(f"/r/{rid}.gif").headers["cache-control"]
        admin = client.get("/admin").text
        assert f'/admin/clips/{rid}/delete' in admin and "Robot Movie (1984)" in admin
        r = client.post(f"/admin/clips/{rid}/delete", follow_redirects=False)
        assert r.status_code == 303
        assert client.get(f"/r/{rid}").status_code == 404


def test_unreachable_r2_keeps_attempts_and_settings_are_trimmed(tmp_path):
    _, s = _app(tmp_path, r2_account_id=" acct ", r2_bucket="b\t")
    assert s.r2_account_id == "acct" and s.r2_bucket == "b"
    _seed(s)

    def down(req):
        raise httpx.ConnectError("Name or service not known")

    pub = _publisher(down)
    c, rid = _done_render(s)
    assert publish.retry_pending(c, s, pub) == 0
    row = c.execute("SELECT * FROM renders WHERE id = ?", (rid,)).fetchone()
    assert row["publish_attempts"] == 0 and "unreachable" in row["publish_error"]


def test_new_render_is_published_before_done(tmp_path):
    _, s = _app(tmp_path)
    _seed(s)
    fake = FakeR2()
    c, rid = _done_render(s)
    with c:
        c.execute("UPDATE renders SET status = 'running' WHERE id = ?", (rid,))
    pub = _publisher(fake)
    assert publish.publish_render(c, s, pub, rid) is None  # not done yet, and not called from the renderer
    assert publish.publish_render(c, s, pub, rid, rendering=True) == f"https://gifs.example.com/g/{rid}.gif"


def test_hits_are_counted_per_day_and_skip_the_creators_own_page(tmp_path):
    app, s = _app(tmp_path, hit_key=" k3y ")
    _seed(s)
    c, rid = _done_render(s)
    with c:
        c.execute("INSERT INTO users (plex_id, username, status) VALUES (7, 'maker', 'approved')")
        c.execute("UPDATE renders SET user_id = 7, published_url = ? WHERE id = ?",
                  (f"https://gifs.example.com/g/{rid}.gif", rid))
    hits = lambda: c.execute("SELECT hit_count FROM renders WHERE id = ?", (rid,)).fetchone()[0]
    with TestClient(app) as client:
        # the Worker's report, which needs the shared key
        assert client.post(f"/api/hits/{rid}").status_code == 403
        assert client.post(f"/api/hits/{rid}", headers={"x-hit-key": "nope"}).status_code == 403
        assert client.post(f"/api/hits/{rid}", headers={"x-hit-key": "k3y"}).status_code == 204
        assert client.post(f"/api/hits/{'0' * 32}", headers={"x-hit-key": "k3y"}).status_code == 404
        assert hits() == 1
        # the file through this server counts; the share page's own <img> doesn't
        assert client.get(f"/r/{rid}.gif", follow_redirects=False).status_code == 302
        assert client.get(f"/r/{rid}.gif?from=page", follow_redirects=False).status_code == 302
        assert hits() == 2
        # someone other than the creator opening the share page counts, and its <img> is marked
        page = client.get(f"/r/{rid}").text
        assert f'src="https://gifs.example.com/g/{rid}.gif?from=page"' in page
        assert f'og:image" content="https://gifs.example.com/g/{rid}.gif"' in page
        assert hits() == 3
    app2, _ = _app(tmp_path, dev_auth_bypass=True)
    with TestClient(app2) as client:
        admin = client.get("/admin").text
        assert '<td data-label="Views">3 <span class="muted small">· last ' in admin  # visible, not a tooltip
    row = c.execute("SELECT * FROM render_hits").fetchall()
    assert [(r["render_id"], r["hits"]) for r in row] == [(rid, 3)] and len(row[0]["day"]) == 10
    assert c.execute("SELECT last_hit_at FROM renders WHERE id = ?", (rid,)).fetchone()[0]
    # deleting a clip removes its history too
    assert publish.delete_render(c, s, _publisher(FakeR2()), rid)
    assert c.execute("SELECT COUNT(*) FROM render_hits").fetchone()[0] == 0


def test_hit_endpoint_is_off_without_a_key(tmp_path):
    app, s = _app(tmp_path)
    _seed(s)
    _, rid = _done_render(s)
    with TestClient(app) as client:
        assert client.post(f"/api/hits/{rid}", headers={"x-hit-key": ""}).status_code == 403


def test_admin_tables_sort_by_clicked_column(tmp_path):
    app, s = _app(tmp_path, dev_auth_bypass=True)
    _seed(s)
    c, a = _done_render(s, "a" * 32, size=1000)
    _, b = _done_render(s, "b" * 32, size=3000)
    with c:
        c.execute("UPDATE renders SET hit_count = 9, created_at = '2026-01-01' WHERE id = ?", (a,))
        c.execute("UPDATE renders SET hit_count = 2, created_at = '2026-06-01' WHERE id = ?", (b,))
        c.execute("INSERT INTO users (plex_id, username, status) VALUES (7, 'zed', 'approved'), (8, 'amy', 'pending')")
    order = lambda html: [m for m in re.findall(r'href="/r/([ab]{32})"', html)]
    with TestClient(app) as client:
        page = client.get("/admin").text  # default: newest first
        assert order(page) == [b, a]
        assert re.search(r'<th class="sorted" aria-sort="descending">\s*<a href="[^"]*csort=made&amp;cdir=asc" data-keep-scroll>Made', page)
        assert 'href="/admin?' in page and not re.search(r'href="/admin[^"]*#', page)  # never jump the view
        assert "newest first" in page
        page = client.get("/admin?csort=views&cdir=desc").text
        assert order(page) == [a, b] and "most first" in page
        assert order(client.get("/admin?csort=size&cdir=asc").text) == [a, b]
        assert order(client.get("/admin?csort=size&cdir=desc").text) == [b, a]
        # pending users are in Requests (Approve / Deny), above the Users table, not in it
        page = client.get("/admin").text
        req = page[page.index('id="requests"'):page.index('id="users"')]
        assert "amy" in req and 'value="approve"' in req and 'value="deny"' in req and "zed" not in req
        assert "amy" not in page[page.index('class="users people cards"'):page.index('id="clips"')]
        with c:
            c.execute("INSERT INTO users (plex_id, username, status) VALUES (9, 'bob', 'denied')")
        page = client.get("/admin?usort=user&udir=desc").text
        assert page.index(">zed") < page.index(">bob") and "Z–A" in page
        # one "⋯" menu per row; Remove asks first; denied users can be approved again
        table = page[page.index('class="users people cards"'):page.index('id="clips"')]
        assert table.count('<details class="menu">') == 2 and "confirm('Remove zed?" in table
        assert 'value="approve">Approve again' in table and 'value="make_admin"' in table
        # phone "Sort by" dropdown: each column both ways, the current one selected
        assert re.search(r'<option value="[^"]*usort=user&amp;udir=desc" selected>User, Z–A</option>', page)
        assert re.search(r'<option value="[^"]*usort=login&amp;udir=asc">Last sign-in, oldest first</option>', page)
        # anything unknown falls back to the defaults (the SQL only ever uses the fixed column list)
        page = client.get("/admin?csort=r.id;DROP%20TABLE%20renders&cdir=sideways").text
        assert order(page) == [b, a]


def test_admin_buttons_return_to_the_same_sorted_view(tmp_path):
    app, s = _app(tmp_path, dev_auth_bypass=True)
    _seed(s)
    c, a = _done_render(s, "a" * 32, size=1000)
    with c:
        c.execute("INSERT INTO users (plex_id, username, status) VALUES (7, 'zed', 'pending')")
    back = "/admin?usort=user&udir=desc&csort=views&cdir=desc"
    with TestClient(app) as client:
        page = client.get(back).text
        assert f'name="back" value="{back.replace("&", "&amp;")}"' in page
        r = client.post("/admin/users/7", data={"action": "approve", "back": back}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == back
        r = client.post(f"/admin/clips/{a}/delete", data={"back": back}, follow_redirects=False)
        assert r.headers["location"] == back
        for bad in ("https://evil.example/admin", "//evil.example", "/admin#clips", "/elsewhere"):
            r = client.post("/admin/users/7", data={"action": "approve", "back": bad}, follow_redirects=False)
            assert r.headers["location"] == "/admin"
