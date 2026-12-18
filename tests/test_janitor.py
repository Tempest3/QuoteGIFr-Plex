import os

from quotegifr import janitor


def _file(d, name, size, mtime):
    p = d / name
    p.write_bytes(b"x" * size)
    os.utime(p, (mtime, mtime))
    return p


def test_ttl_then_lru(tmp_path):
    _file(tmp_path, "old.gif", 10, 0)
    _file(tmp_path, "a.gif", 10, 900)
    _file(tmp_path, "b.gif", 10, 950)
    _file(tmp_path, "c.gif", 10, 990)
    res = janitor.prune(tmp_path, max_bytes=20, max_age_s=500, now=1000)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["b.gif", "c.gif"]
    assert res.removed == 2 and res.remaining_bytes == 20


def test_published_evicted_first(tmp_path):
    _file(tmp_path, "pub.gif", 10, 999)
    _file(tmp_path, "local.gif", 10, 100)
    janitor.prune(tmp_path, max_bytes=10, evict_first={"pub"}, now=1000)
    assert [p.name for p in tmp_path.iterdir()] == ["local.gif"]
