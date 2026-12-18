import pytest

from quotegifr.pathmap import PathMap, UnmappedPathError


def test_longest_prefix_wins():
    pm = PathMap.parse("/data:/media, /data/tv:/tv")
    assert pm.to_local("/data/tv/Show/ep.mkv") == "/tv/Show/ep.mkv"
    assert pm.to_local("/data/movies/x.mkv") == "/media/movies/x.mkv"


def test_rejects_unmapped_and_traversal():
    pm = PathMap.parse("/data:/media")
    with pytest.raises(UnmappedPathError):
        pm.to_local("/etc/passwd")
    with pytest.raises(UnmappedPathError):
        pm.to_local("/data/../etc/passwd")
    with pytest.raises(UnmappedPathError):
        pm.to_local("/database/x")


def test_empty_map_is_identity():
    assert PathMap.parse("").to_local("/a/b/../c") == "/a/c"


def test_bad_spec():
    with pytest.raises(ValueError):
        PathMap.parse("data:/media")
