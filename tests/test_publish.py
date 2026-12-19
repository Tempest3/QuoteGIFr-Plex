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

    _, rid2 = _done_render(s, "b" * 32, size=1500)  # would go past the 2 KB cap
    assert publish.publish_render(c, s, pub, rid2) is None
    assert "cap" in c.execute("SELECT publish_error FROM renders WHERE id = ?", (rid2,)).fetchone()[0]

    assert publish.delete_render(c, s, pub, rid)
    assert fake.objects == {} and not (s.renders_dir / f"{rid}.gif").exists()
    assert c.execute("SELECT COUNT(*) FROM renders WHERE id = ?", (rid,)).fetchone()[0] == 0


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
        assert f'href="/r/{rid}.gif?download=1"' in page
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
