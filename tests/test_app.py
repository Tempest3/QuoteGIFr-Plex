import time

import pytest
from fastapi.testclient import TestClient

from quotegifr import db, index, subs
from quotegifr.config import Settings
from quotegifr.main import create_app, highlight
from conftest import SAMPLE_SRT


def _app(tmp_path, **kw):
    s = Settings(config_dir=tmp_path / "config", cache_dir=tmp_path / "cache", tmp_dir=tmp_path / "tmp",
                 plex_url="", sync_interval_min=0, hwaccel="none", **kw)
    return create_app(s), s


def _seed(settings, video_dir="/nonexistent"):
    settings.ensure_dirs()
    c = db.connect(settings.db_path)
    db.migrate(c)
    with c:
        c.execute("INSERT INTO media (rating_key, kind, title, year, file_path, duration_ms, playable)"
                  " VALUES (1, 'movie', 'Robot Movie', 1984, '/data/movies/sample.mkv', 6000, 1)")
        for ep, (season, num) in enumerate([(1, 1), (1, 2), (5, 2)], start=10):
            c.execute("INSERT INTO media (rating_key, kind, title, show_key, show_title, season, episode, playable)"
                      " VALUES (?, 'episode', ?, 100, 'Stargate SG-1', ?, ?, 1)", (ep, f"Ep {ep}", season, num))
    index.replace_lines(c, 1, subs.parse(SAMPLE_SRT, fmt="srt"))
    for ep in (10, 11, 12):
        index.replace_lines(c, ep, [subs.Line(0, 1000, 2000, f"Indeed, said Teal'c in episode {ep}.")])
    c.close()


def test_healthz_without_auth(tmp_path):
    app, s = _app(tmp_path)
    with TestClient(app) as client:
        assert client.get("/healthz").json()["db"] is True
        assert client.get("/").status_code == 503  # no login yet and no dev bypass
    assert (tmp_path / "config" / "session.key").exists()
    assert (tmp_path / "cache" / "renders").is_dir()


def test_search_scopes(tmp_path):
    app, s = _app(tmp_path, dev_auth_bypass=True)
    _seed(s)
    with TestClient(app) as client:
        def keys(**params):
            html = client.get("/", params=params).text
            return sorted(int(k) for k in __import__("re").findall(r'href="/clip/(\d+)/', html))

        assert keys(q="indeed") == [10, 11, 12]
        assert keys(q="indeed", show=100) == [10, 11, 12]
        assert keys(q="indeed", show=100, season=1) == [10, 11]
        assert keys(q="indeed", show=100, season=5, episode=12) == [12]
        assert keys(q="indeed", movie=1) == []
        assert keys(q="vista", movie=1) == [1]
        # episode without season is ignored; bogus show falls back to everything
        assert keys(q="indeed", show=100, episode=12) == [10, 11, 12]
        assert keys(q="indeed", show=999) == [10, 11, 12]
        r = client.get("/", params={"q": "the"})
        assert "too common" in r.text
        assert "too common" not in client.get("/", params={"q": "the", "movie": 1}).text


def test_scope_picker_api(tmp_path):
    app, s = _app(tmp_path, dev_auth_bypass=True)
    _seed(s)
    with TestClient(app) as client:
        res = client.get("/api/titles", params={"q": "star"}).json()["results"]
        assert res == [{"kind": "show", "key": 100, "title": "Stargate SG-1", "year": None, "searchable": 1, "items": 3}]
        assert client.get("/api/titles", params={"q": "robot"}).json()["results"][0]["kind"] == "movie"
        assert [x["season"] for x in client.get("/api/shows/100/seasons").json()["seasons"]] == [1, 5]
        eps = client.get("/api/shows/100/seasons/5/episodes").json()["episodes"]
        assert [(e["key"], e["episode"]) for e in eps] == [(12, 2)]


def test_search_escapes_subtitle_html(tmp_path):
    app, s = _app(tmp_path, dev_auth_bypass=True)
    _seed(s)
    c = db.connect(s.db_path)
    index.replace_lines(c, 1, [subs.Line(0, 0, 1000, "<b onmouseover=x>bold</b> claim")])
    c.close()
    with TestClient(app) as client:
        html = client.get("/", params={"q": "claim"}).text
        assert "<b onmouseover" not in html and "&lt;b onmouseover=x&gt;" in html


def test_render_validation(tmp_path):
    app, s = _app(tmp_path, dev_auth_bypass=True)
    _seed(s)
    with TestClient(app) as client:
        bad = client.post("/api/renders", json={"media_key": 1, "start_idx": 0, "end_idx": 10})
        assert bad.status_code == 422 and "don't exist" in bad.json()["detail"]
        bad = client.post("/api/renders", json={"media_key": 1, "start_idx": 0, "end_idx": 0, "width": 4000})
        assert bad.status_code == 422
        assert client.get("/r/notanid").status_code == 404
        bad = client.post("/api/renders", json={"media_key": 1, "start_idx": 0, "end_idx": 50})
        assert "too many" in bad.json()["detail"]


def test_render_end_to_end(tmp_path, sample_video):
    app, s = _app(tmp_path, dev_auth_bypass=True, path_map=f"/data/movies:{sample_video.parent}")
    _seed(s)
    with TestClient(app) as client:
        assert client.get("/clip/1/2").status_code == 200
        r = client.post("/api/renders", json={"media_key": 1, "start_idx": 1, "end_idx": 2, "width": 320, "fps": 10})
        assert r.status_code == 202, r.text
        rid = r.json()["id"]
        for _ in range(100):
            st = client.get(f"/api/renders/{rid}").json()
            if st["status"] in ("done", "error"):
                break
            time.sleep(0.1)
        assert st["status"] == "done", st
        f = client.get(st["file"])
        assert f.status_code == 200 and f.content[:6] == b"GIF89a"
        assert "immutable" in f.headers["cache-control"]
        page = client.get(f"/r/{rid}").text
        assert "be back" in page and "Robot Movie (1984)" in page
        assert "Hasta" not in page  # line 3 starts inside the padding but wasn't selected

        # evicted from cache -> transparently re-rendered from the recipe
        (s.renders_dir / f"{rid}.gif").unlink()
        f2 = client.get(f"/r/{rid}.gif")
        assert f2.status_code == 200 and f2.content[:6] == b"GIF89a"


def test_highlight_escapes_subtitle_html():
    out = str(highlight("<script>x</script> \x02back\x03"))
    assert out == "&lt;script&gt;x&lt;/script&gt; <mark>back</mark>"
