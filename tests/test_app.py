import html as html_lib
import json
import re
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from quotegifr import db, index, render, subs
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
        r = client.get("/", follow_redirects=False)  # not signed in, no dev bypass
        assert r.status_code == 303 and r.headers["location"].startswith("/login")
    assert (tmp_path / "config" / "session.key").exists()
    assert (tmp_path / "cache" / "renders").is_dir()


def test_search_scopes(tmp_path):
    app, s = _app(tmp_path, dev_auth_bypass=True)
    _seed(s)
    with TestClient(app) as client:
        def keys(**params):
            html = client.get("/", params=params).text
            return sorted(int(k) for k in __import__("re").findall(r'href="/clip/(\d+)/', html))

        assert keys(q="indeed") == []  # quotes are only searched inside a title
        assert keys(q="indeed", show=100) == [10, 11, 12]
        assert keys(q="indeed", show=100, season=1) == [10, 11]
        assert keys(q="indeed", show=100, season=5, episode=12) == [12]
        assert keys(q="indeed", movie=1) == []
        assert keys(q="vista", movie=1) == [1]
        # episode without season is ignored; bogus show falls back to everything
        assert keys(q="indeed", show=100, episode=12) == [10, 11, 12]
        assert keys(q="indeed", show=999) == []  # an unknown title goes back to the titles
        assert keys(q="vis", movie=1) == [1] == keys(q="hasta la v", movie=1)  # searched while typing
        # A quote with no title (an old link) only gets a note; no box ever starts with old text.
        home = client.get("/", params={"q": "the way"}).text
        assert "Pick a movie or show first" in home and "the way" not in home
        assert 'data-role="find"' in home and 'name="q"' not in home  # one box: find a title
        assert "zzz" not in client.get("/", params={"find": "zzz"}).text
        page = client.get("/", params={"q": "the", "movie": 1}).text
        assert ">Search</button>" not in page and 'id="results"' in page
        assert "too common" not in page and "Search Robot Movie" in page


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
        html = client.get("/", params={"q": "claim", "movie": 1}).text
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
        assert "max-age=3600" in f.headers["cache-control"]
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


def _wait(client, rid):
    for _ in range(100):
        st = client.get(f"/api/renders/{rid}").json()
        if st["status"] in ("done", "error"):
            return st
        time.sleep(0.1)
    raise AssertionError("render did not finish")


def test_editor_trim_captions_preview_and_reopen(tmp_path, sample_video):
    app, s = _app(tmp_path, dev_auth_bypass=True, path_map=f"/data/movies:{sample_video.parent}")
    _seed(s)
    with TestClient(app) as client:
        # lines API for "load more"
        lines = client.get("/api/media/1/lines", params={"start": 0, "end": 3}).json()["lines"]
        assert [ln["idx"] for ln in lines] == [0, 1, 2, 3]
        assert client.get("/api/media/1/lines", params={"start": 0, "end": 99}).status_code == 422

        # exact frame for a trim handle (cached on disk)
        f = client.get("/api/media/1/frame", params={"t": 2503, "w": 320})
        assert f.status_code == 200 and f.content[:2] == b"\xff\xd8"
        assert (s.thumbs_dir / "1" / f"2500_320{render.LOOK}.jpg").exists()
        assert client.get("/api/media/1/frame", params={"t": 0, "w": 999}).status_code == 422
        assert client.get("/api/media/1/frame", params={"t": 999999}).status_code == 422

        # trims must stay near the selected lines; overlong is refused
        body = {"media_key": 1, "start_idx": 1, "end_idx": 1}
        assert client.post("/api/renders", json=body | {"start_ms": 0, "end_ms": 20000}).status_code == 422
        assert client.post("/api/renders", json=body | {"start_ms": 0, "end_ms": 99999}).status_code == 422

        # quick preview: small MP4, cached by recipe
        p = client.post("/api/previews", json=body | {"start_ms": 1800, "end_ms": 3600}).json()
        assert p["start_ms"] == 1800 and p["end_ms"] == 3600
        v = client.get(p["url"])
        assert v.status_code == 200 and v.content[4:8] == b"ftyp"
        assert client.post("/api/previews", json=body | {"start_ms": 1800, "end_ms": 3600}).json()["url"] == p["url"]

        # trimmed render with an edited caption
        r = client.post("/api/renders", json=body | {"end_idx": 2, "start_ms": 1900, "end_ms": 4500,
                                                     "captions": {"1": "Custom words", "2": ""}, "fmt": "mp4",
                                                     "caption_size": "l"})
        assert r.status_code == 202, r.text
        rid = r.json()["id"]
        assert _wait(client, rid)["status"] == "done"
        page = client.get(f"/r/{rid}").text
        assert "Custom words" in page and "be back" not in page and "la la" not in page
        assert f'/clip/1/1?from={rid}' in page  # "Edit this clip"

        # reopening restores selection, trim, options and caption edits
        html = client.get(f"/clip/1/1", params={"from": rid}).text
        init = json.loads(html_lib.unescape(re.search(r'data-init="([^"]*)"', html).group(1)))
        assert init["start_idx"] == 1 and init["end_idx"] == 2
        assert (init["in_ms"], init["out_ms"], init["fmt"]) == (1900, 4500, "mp4")
        assert init["captions"] == {"1": "Custom words", "2": ""}
        assert init["caption_size"] == "l"
        assert client.post("/api/previews", json=body | {"caption_size": "xl"}).status_code == 422

        # the subtitle was re-read with an extra line at the start, so the old line numbers are off by one:
        # the lines are found again by time, and the edits (made to the old text) are dropped
        c = db.connect(s.db_path)
        index.replace_lines(c, 1, [subs.Line(0, 0, 400, "New first line")]
                            + [subs.Line(ln.idx + 1, ln.start_ms, ln.end_ms, ln.text)
                               for ln in subs.parse(SAMPLE_SRT, fmt="srt")])
        html = client.get(f"/clip/1/1", params={"from": rid}).text
        init = json.loads(html_lib.unescape(re.search(r'data-init="([^"]*)"', html).group(1)))
        assert (init["start_idx"], init["end_idx"]) == (2, 3)
        assert (init["in_ms"], init["out_ms"]) == (1900, 4500) and init["captions"] == {}

        # re-timed far away: lines at the clip's time are used, and the trim starts afresh
        index.replace_lines(c, 1, [subs.Line(ln.idx, ln.start_ms + 60000, ln.end_ms + 60000, ln.text)
                                   for ln in subs.parse(SAMPLE_SRT, fmt="srt")])
        c.close()
        html = client.get(f"/clip/1/1", params={"from": rid}).text
        init = json.loads(html_lib.unescape(re.search(r'data-init="([^"]*)"', html).group(1)))
        assert init["start_idx"] == 0 and init["in_ms"] is None


def test_clip_page_end_param_and_nav(tmp_path):
    app, s = _app(tmp_path, dev_auth_bypass=True)
    _seed(s)
    with TestClient(app) as client:
        html = client.get("/clip/1/0", params={"end": 2}).text
        init = json.loads(html_lib.unescape(re.search(r'data-init="([^"]*)"', html).group(1)))
        assert (init["start_idx"], init["end_idx"]) == (0, 2)
        assert 'data-role="back-to-results"' in html and ">New search<" not in html  # the logo goes home
        assert client.get("/clip/1/77").status_code == 404


def test_browse_grids_and_transcript(tmp_path):
    """Nothing searched: movie/show grids, season and episode grids, and an episode transcript."""
    app, s = _app(tmp_path, dev_auth_bypass=True)
    _seed(s)
    c = db.connect(s.db_path)
    with c:
        c.execute("UPDATE media SET season_key = 200 + season WHERE kind = 'episode'")
    with TestClient(app) as client:
        movies = client.get("/").text
        assert 'href="/?movie=1"' in movies and "/art/1/poster.jpg" in movies
        assert 'href="/?show=100"' in client.get("/?tab=shows").text
        assert 'href="/?tab=shows" data-keep-scroll' in movies  # tabs must not jump to an anchor
        seasons = client.get("/?show=100").text
        assert "/art/201/poster.jpg" in seasons and "/art/205/poster.jpg" in seasons
        assert 'href="/?show=100&season=5"' in seasons.replace("&amp;", "&")
        eps = client.get("/?show=100&season=5").text
        assert "/art/12/still.jpg" in eps and "/art/10/still.jpg" not in eps
        tr = client.get("/?show=100&season=5&episode=12").text
        assert 'class="transcript"' in tr and 'href="/clip/12/0"' in tr and "Teal&#39;c in episode 12" in tr
        assert 'class="transcript"' in client.get("/?movie=1").text
        assert 'data-role="grid"' not in client.get("/?q=indeed").text  # searching hides browse
        # the artwork proxy refuses unknown keys and sizes without contacting Plex
        assert client.get("/art/999999/poster.jpg").status_code == 404
        assert client.get("/art/12/huge.jpg").status_code == 404


def test_unusable_video_is_refused_with_reason(tmp_path):
    app, s = _app(tmp_path, dev_auth_bypass=True)
    _seed(s)
    c = db.connect(s.db_path)
    with c:
        c.execute("UPDATE media SET playable = 0, video_problem = 'the video file is incomplete (only 61% of it is on the server)'"
                  " WHERE rating_key = 1")
    with TestClient(app) as client:
        r = client.get("/api/media/1/frame", params={"t": 1000})
        assert r.status_code == 404 and "incomplete (only 61%" in r.json()["detail"]
        assert "incomplete (only 61%" in client.get("/clip/1/0").text
        assert "incomplete (only 61%" in client.get("/?movie=1").text
        r = client.post("/api/previews", json={"media_key": 1, "start_idx": 0, "end_idx": 0})
        assert r.status_code in (404, 422) and "incomplete" in r.json()["detail"]


def test_static_assets_are_versioned(tmp_path):
    app, s = _app(tmp_path)
    with TestClient(app) as client:
        html = client.get("/login").text
        css = re.search(r'href="[^"]*/static/style\.css\?v=([0-9a-f]{10})"', html)
        js = re.search(r'src="[^"]*/static/app\.js\?v=([0-9a-f]{10})"', html)
        assert css and js and css.group(1) != js.group(1)
        assert client.get("/static/style.css?v=" + css.group(1)).status_code == 200


def test_editor_warns_about_dolby_vision_profile_5(tmp_path, monkeypatch):
    from pathlib import Path
    from quotegifr import jobs, render, web
    app, s = _app(tmp_path, dev_auth_bypass=True)
    _seed(s)
    web._video_notes.clear()
    probes = []
    monkeypatch.setattr(jobs, "resolve_source", lambda conn, settings, key: ({"file_size": 1}, Path("/x.mkv")))

    def fake_probe(path):
        probes.append(path)
        return render.VideoInfo(width=3840, height=2160, sar=1.0, hdr=True, duration_ms=6000, dv_profile=5)
    monkeypatch.setattr(render, "probe", fake_probe)
    with TestClient(app) as client:
        assert 'id="video-note" hidden' in client.get("/clip/1/0").text
        r = client.get("/api/media/1/video-notes").json()
        assert "Dolby Vision profile 5" in r["warning"]
        client.get("/api/media/1/video-notes")
        assert len(probes) == 1  # cached

        monkeypatch.setattr(render, "probe", lambda p: render.VideoInfo(
            width=3840, height=2160, sar=1.0, hdr=True, duration_ms=6000, transfer="smpte2084", dv_profile=8))
        web._video_notes.clear()
        assert client.get("/api/media/1/video-notes").json() == {"warning": None}


def test_rows_of_a_line_can_be_picked(tmp_path, sample_video):
    app, s = _app(tmp_path, dev_auth_bypass=True, path_map=f"/data/movies:{sample_video.parent}")
    _seed(s)
    with TestClient(app) as client:
        # only the second row of line 3: the caption is that row, and the clip starts just before it (estimated)
        p = client.post("/api/previews", json={"media_key": 1, "start_idx": 3, "end_idx": 3, "start_row": 1})
        assert p.status_code == 200, p.text
        assert p.json()["start_ms"] == 5638 - 250
        r = client.post("/api/renders", json={"media_key": 1, "start_idx": 2, "end_idx": 3, "end_row": 0, "fmt": "mp4"})
        assert r.status_code == 202, r.text
        rid = r.json()["id"]
        assert _wait(client, rid)["status"] == "done"
        page = client.get(f"/r/{rid}").text
        assert "Hasta la vista" in page and "Baby" not in page
        init = json.loads(html_lib.unescape(re.search(r'data-init="([^"]*)"',
                                                      client.get("/clip/1/2", params={"from": rid}).text).group(1)))
        assert (init["start_idx"], init["end_idx"], init["start_row"], init["end_row"]) == (2, 3, 0, 0)
        assert init["captions"] == {}  # chosen rows are not caption edits
        # rows that don't exist, or a backwards range inside one line
        bad = {"media_key": 1, "start_idx": 3, "end_idx": 3}
        assert client.post("/api/previews", json=bad | {"start_row": 2}).status_code == 422
        assert client.post("/api/previews", json=bad | {"start_row": 1, "end_row": 0}).status_code == 422


def test_filmstrip(tmp_path, sample_video):
    app, s = _app(tmp_path, dev_auth_bypass=True, path_map=f"/data/movies:{sample_video.parent}")
    _seed(s)
    with TestClient(app) as client:
        r = client.get("/api/media/1/strip", params={"start": 1000, "n": 8})
        assert r.status_code == 200 and r.content[:2] == b"\xff\xd8"
        assert (s.thumbs_dir / "1" / f"strip_1000_8_{render.STRIP_WIDTH}{render.LOOK}.jpg").exists()
        assert client.get("/api/media/1/strip", params={"start": 1100, "n": 8}).status_code == 422
        assert client.get("/api/media/1/strip", params={"start": 0, "n": 999}).status_code == 422
    w = render.probe(s.thumbs_dir / "1" / f"strip_1000_8_{render.STRIP_WIDTH}{render.LOOK}.jpg").width
    assert w == 8 * render.STRIP_WIDTH


def test_my_clips_home_intro_and_failed_render(tmp_path):
    app, s = _app(tmp_path, dev_auth_bypass=True)
    _seed(s)
    with TestClient(app) as client:
        home = client.get("/").text
        assert 'class="intro"' in home and "<h1" in home  # explained until the first clip
        assert 'href="/mine"' in home and ">New search<" not in home  # account menu, one header
        assert "No clips yet" in client.get("/mine").text

        c = db.connect(s.db_path)
        rid = __import__("uuid").uuid4().hex
        recipe = {"fmt": "gif", "source_lines": [1, 1], "captions": [{"text": "Hasta la vista,\nbaby."}]}
        with c:
            c.execute("INSERT INTO renders (id, user_id, media_key, start_ms, end_ms, recipe_json, status, error)"
                      " VALUES (?, NULL, 1, 0, 1000, ?, 'error', 'ffmpeg broke')", (rid, json.dumps(recipe)))
        c.close()

        mine = client.get("/mine").text
        assert "Hasta la vista, baby." in mine and "Robot Movie" in mine and "failed" in mine
        assert 'data-action="copy"' not in mine  # nothing to copy from a failed clip
        assert 'class="intro"' not in client.get("/").text
        page = client.get(f"/r/{rid}").text
        assert "Rendering failed" in page and "Back to the editor" in page and f"/clip/1/1?from={rid}" in page


def test_original_title_is_kept_for_the_title_filter(tmp_path):
    from quotegifr import catalog
    from quotegifr.plex import Item
    md = {"ratingKey": "7", "type": "movie", "title": "Amélie", "originalTitle": "Le Fabuleux Destin d'Amélie Poulain"}
    assert Item.from_metadata(md).original_title == "Le Fabuleux Destin d'Amélie Poulain"
    assert Item.from_metadata(md | {"type": "episode", "originalTitle": "x"}).original_title is None
    app, s = _app(tmp_path, dev_auth_bypass=True)
    _seed(s)
    c = db.connect(s.db_path)
    with c:
        c.execute("UPDATE media SET original_title = 'Robo Film' WHERE rating_key = 1")
    assert catalog.movies_grid(c)[0]["original_title"] == "Robo Film"
    c.close()
    with TestClient(app) as client:
        assert 'data-title="Robot Movie|Robo Film"' in client.get("/").text


def test_admin_rereads_a_titles_subtitles(tmp_path, monkeypatch):
    from quotegifr import web
    from test_indexer import FakePlex, md

    app, s = _app(tmp_path, dev_auth_bypass=True)
    s.plex_url = "http://plex.invalid"
    _seed(s)
    fake = FakePlex([md(1)])
    fake.close = lambda: None
    monkeypatch.setattr(web, "PlexClient", lambda *a, **k: fake)
    with TestClient(app) as client:
        page = client.get("/", params={"movie": 1}).text
        assert 'action="/admin/reread"' in page and "Re-read subtitles from Plex" in page
        r = client.post("/admin/reread", data={"movie": "1"}, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/?movie=1&reread=1,0,")
        assert fake.downloads == [10]
        page = client.get(r.headers["location"]).text
        assert "Subtitles read again from Plex: 1 title updated" in page
        assert client.post("/admin/reread", data={}).status_code == 422

        # Plex doesn't answer: said on the title's page (Cloudflare would hide a 502's text)
        def down(keys):
            raise httpx.ConnectError("refused")
        monkeypatch.setattr(fake, "metadata", down)
        r = client.post("/admin/reread", data={"movie": "1"})
        assert r.status_code == 200 and "read this from Plex" in r.text and 'action="/admin/reread"' in r.text
        monkeypatch.undo()
        monkeypatch.setattr(web, "PlexClient", lambda *a, **k: fake)

        # deleted from Plex
        fake.items.clear()
        r = client.post("/admin/reread", data={"movie": "1"})
        assert r.status_code == 200 and "This title is no longer in Plex" in r.text
        assert "Subtitles read again" not in r.text

        # and then removed by a sync, with the page still open
        c = db.connect(s.db_path)
        with c:
            c.execute("DELETE FROM media WHERE rating_key = 1")
        c.close()
        r = client.post("/admin/reread", data={"movie": "1"})
        assert r.status_code == 200 and "have been removed from Plex" in r.text
