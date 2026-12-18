from datetime import datetime

from quotegifr import index, indexer
from quotegifr.config import Settings
from conftest import SAMPLE_SRT

SIDE = {"streamType": 3, "id": 100, "codec": "srt", "languageCode": "eng", "key": "/library/streams/100", "index": 3}


def md(key, updated=1, streams=None, size=10, title=None):
    return {"ratingKey": str(key), "type": "movie", "title": title or f"Movie {key}", "year": 2000,
            "updatedAt": updated, "duration": 60000,
            "Media": [{"Part": [{"file": f"/data/movies/{key}.mkv", "size": size,
                                 "Stream": [dict(SIDE, id=key * 10)] if streams is None else streams}]}]}


class FakePlex:
    def __init__(self, items):
        self.items = {int(m["ratingKey"]): m for m in items}
        self.metadata_calls = 0
        self.downloads = []

    def sections(self):
        return [{"key": "1", "type": "movie", "title": "Movies"}]

    def list_items(self, sid, stype):
        return [{"ratingKey": m["ratingKey"], "updatedAt": m["updatedAt"]} for m in self.items.values()]

    def metadata(self, keys):
        self.metadata_calls += 1
        return [self.items[k] for k in keys]

    def download_stream(self, stream_id):
        self.downloads.append(stream_id)
        if stream_id == 666:
            raise RuntimeError("boom")
        return SAMPLE_SRT.encode("utf-8")


def settings(tmp_path):
    return Settings(config_dir=tmp_path, sub_langs="en")


def test_sync_index_and_incremental(conn, tmp_path):
    plex = FakePlex([md(1), md(2, streams=[]), md(3, size=0)])
    s = settings(tmp_path)
    st = indexer.sync_library(conn, plex, s)
    assert (st.seen, st.added, st.no_subs) == (3, 2, 1)
    ist = indexer.index_pending_plex(conn, plex, s)
    assert (ist.indexed, ist.failed) == (2, 0)
    assert {h.media_key for h in index.search(conn, '"be back"')} == {1, 3}
    assert conn.execute("SELECT playable FROM media WHERE rating_key = 3").fetchone()[0] == 0

    # nothing changed -> no metadata fetches, nothing to index
    plex.metadata_calls = 0
    st = indexer.sync_library(conn, plex, s)
    assert plex.metadata_calls == 0 and st.fetched == 0

    # same track, bumped updatedAt -> refetched but not re-downloaded
    plex.items[1] = md(1, updated=2)
    plex.downloads.clear()
    indexer.sync_library(conn, plex, s)
    indexer.index_pending_plex(conn, plex, s)
    assert plex.downloads == []

    # new subtitle track -> re-downloaded
    plex.items[1] = md(1, updated=3, streams=[dict(SIDE, id=555)])
    indexer.sync_library(conn, plex, s)
    indexer.index_pending_plex(conn, plex, s)
    assert plex.downloads == [555]


def test_removed_items_are_deleted_but_empty_listing_is_ignored(conn, tmp_path):
    s = settings(tmp_path)
    plex = FakePlex([md(k) for k in range(1, 31)])
    indexer.sync_library(conn, plex, s)
    indexer.index_pending_plex(conn, plex, s)
    del plex.items[30]
    assert indexer.sync_library(conn, plex, s).removed == 1
    assert index.search(conn, "vista", media_key=30) == []
    plex.items.clear()
    assert indexer.sync_library(conn, plex, s).removed == 0
    assert conn.execute("SELECT COUNT(*) FROM media").fetchone()[0] == 29


def test_download_errors_are_recorded(conn, tmp_path):
    s = settings(tmp_path)
    plex = FakePlex([md(1, streams=[dict(SIDE, id=666)])])
    indexer.sync_library(conn, plex, s)
    st = indexer.index_pending_plex(conn, plex, s)
    assert st.failed == 1
    row = conn.execute("SELECT sub_status, sub_error FROM media").fetchone()
    assert row[0] == "error" and "boom" in row[1]


def test_extract_embedded_from_local_file(conn, tmp_path, sample_video):
    s = Settings(config_dir=tmp_path, path_map=f"/data/movies:{sample_video.parent}")
    emb = {"streamType": 3, "id": 77, "codec": "srt", "languageCode": "eng", "index": 1}
    m = md(1, streams=[emb])
    m["Media"][0]["Part"][0]["file"] = f"/data/movies/{sample_video.name}"
    indexer.sync_library(conn, FakePlex([m]), s)
    st = indexer.extract_embedded(conn, s)
    assert st.indexed == 1, st.errors
    assert index.search(conn, "vista")[0].media_key == 1
    assert list(s.subs_dir.iterdir())  # cached for next time


def test_in_window():
    at = lambda h, m=0: datetime(2026, 1, 1, h, m)  # noqa: E731
    assert indexer.in_window("02:00-06:00", at(3))
    assert not indexer.in_window("02:00-06:00", at(6))
    assert indexer.in_window("22:00-04:00", at(23)) and indexer.in_window("22:00-04:00", at(1))
    assert not indexer.in_window("22:00-04:00", at(12))
    assert indexer.in_window("", at(12))
