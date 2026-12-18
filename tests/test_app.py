from fastapi.testclient import TestClient

from quotegifr.config import Settings
from quotegifr.main import create_app, highlight


def test_healthz_and_home(tmp_path):
    app = create_app(Settings(config_dir=tmp_path / "config", cache_dir=tmp_path / "cache",
                              tmp_dir=tmp_path / "tmp"))
    with TestClient(app) as client:
        r = client.get("/healthz")
        assert r.status_code in (200, 503)
        assert r.json()["db"] is True
        assert client.get("/").status_code == 200
    assert (tmp_path / "config" / "quotegifr.db").exists()
    assert (tmp_path / "config" / "session.key").exists()
    assert (tmp_path / "cache" / "renders").is_dir()
    assert not (tmp_path / "config" / "renders").exists()


def test_highlight_escapes_subtitle_html():
    out = str(highlight("<script>x</script> \x02back\x03"))
    assert out == "&lt;script&gt;x&lt;/script&gt; <mark>back</mark>"
