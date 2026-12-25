from datetime import datetime

import httpx

from quotegifr import index, indexer
from quotegifr.config import Settings
from conftest import SAMPLE_SRT

SIDE = {"streamType": 3, "id": 100, "codec": "srt", "languageCode": "eng", "key": "/library/streams/100", "index": 3}


def md(key, updated=1, streams=None, size=10, title=None, file=None):
    return {"ratingKey": str(key), "type": "movie", "title": title or f"Movie {key}", "year": 2000,
            "updatedAt": updated, "duration": 60000,
            "Media": [{"Part": [{"file": file or f"/data/movies/{key}.mkv", "size": size,
                                 "Stream": [dict(SIDE, id=key * 10)] if streams is None else streams}]}]}


class FakePlex:
    def __init__(self, items):
        self.items = {int(m["ratingKey"]): m for m in items}
        self.metadata_calls = 0
        self.downloads = []

    def sections(self):
        return [{"key": "1", "type": "movie", "title": "Movies"}]

    def list_items(self, sid, stype):
        # Like Plex: the listing has the parts' file and size, but no streams.
        return [{"ratingKey": m["ratingKey"], "updatedAt": m["updatedAt"],
                 "Media": [{"Part": [{k: v for k, v in pt.items() if k != "Stream"}
                                     for pt in m["Media"][0]["Part"]]}]}
                for m in self.items.values()]

    def metadata(self, keys):
        self.metadata_calls += 1
        return [self.items[k] for k in keys if k in self.items]

    def download_stream(self, stream_id):
        self.downloads.append(stream_id)
        if stream_id == 666:
            raise RuntimeError("boom")
        live = {st["id"] for m in self.items.values() for st in m["Media"][0]["Part"][0]["Stream"]}
        if stream_id not in live:  # like Plex for a deleted sidecar
            req = httpx.Request("GET", f"http://plex/library/streams/{stream_id}")
            raise httpx.HTTPStatusError("404", request=req, response=httpx.Response(404, request=req))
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

    # same track, bumped updatedAt (e.g. "Refresh Metadata" after the sidecar was replaced under the same name,
    # which keeps the stream id) -> the sidecar is read again
    plex.items[1] = md(1, updated=2)
    plex.downloads.clear()
    indexer.sync_library(conn, plex, s)
    indexer.index_pending_plex(conn, plex, s)
    assert plex.downloads == [10]

    # an unknown earlier updatedAt (cleared by a migration) doesn't count as a change
    conn.execute("UPDATE media SET plex_updated_at = NULL WHERE rating_key = 3")
    plex.downloads.clear()
    indexer.sync_library(conn, plex, s)
    indexer.index_pending_plex(conn, plex, s)
    assert plex.downloads == []

    # new subtitle track -> re-downloaded
    plex.items[1] = md(1, updated=3, streams=[dict(SIDE, id=555)])
    indexer.sync_library(conn, plex, s)
    indexer.index_pending_plex(conn, plex, s)
    assert plex.downloads == [555]


def test_renamed_file_is_picked_up_without_updated_at_change(conn, tmp_path):
    # Plex often keeps updatedAt when a file is renamed or moved (seen with 4k+ episodes).
    plex = FakePlex([md(1), md(2)])
    s = settings(tmp_path)
    indexer.sync_library(conn, plex, s)
    indexer.index_pending_plex(conn, plex, s)
    plex.items[1] = md(1, file="/data/movies/Movie 1 [h265].mkv")
    plex.items[2] = md(2, size=11)
    plex.downloads.clear()
    st = indexer.sync_library(conn, plex, s)
    assert st.fetched == 2
    rows = dict(conn.execute("SELECT rating_key, file_path FROM media").fetchall())
    assert rows[1] == "/data/movies/Movie 1 [h265].mkv"
    assert conn.execute("SELECT file_size FROM media WHERE rating_key = 2").fetchone()[0] == 11
    indexer.index_pending_plex(conn, plex, s)
    assert plex.downloads == []  # same subtitle track: the index is kept
    assert indexer.sync_library(conn, plex, s).fetched == 0


def test_refresh_item_rereads_one_title(conn, tmp_path):
    plex = FakePlex([md(1)])
    s = settings(tmp_path)
    indexer.sync_library(conn, plex, s)
    plex.items[1] = md(1, file="/data/movies/moved/1.mkv")
    s = Settings(config_dir=tmp_path, sub_langs="en", plex_url="http://plex", plex_token="t")
    assert indexer.refresh_item(conn, s, 1, plex=plex)
    assert conn.execute("SELECT file_path FROM media WHERE rating_key = 1").fetchone()[0] == "/data/movies/moved/1.mkv"
    plex.items.clear()
    plex.metadata = lambda keys: []
    assert not indexer.refresh_item(conn, s, 1, plex=plex)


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


def test_embedded_track_is_not_reextracted_for_a_metadata_refresh(conn, tmp_path):
    emb = {"streamType": 3, "id": 70, "codec": "srt", "languageCode": "eng", "index": 2}
    plex = FakePlex([md(7, streams=[emb])])
    s = settings(tmp_path)
    indexer.sync_library(conn, plex, s)
    conn.execute("UPDATE media SET sub_status = 'indexed' WHERE rating_key = 7")  # as if extracted
    plex.items[7] = md(7, updated=2, streams=[emb])
    indexer.sync_library(conn, plex, s)
    assert conn.execute("SELECT sub_status FROM media WHERE rating_key = 7").fetchone()[0] == "indexed"


def _status(conn, key):
    return tuple(conn.execute("SELECT sub_stream_id, sub_status FROM media WHERE rating_key = ?", (key,)).fetchone())


def test_reread_downloads_a_same_named_replacement_again(conn, tmp_path):
    # Bazarr's upload overwrote the sidecar: same stream id, same updatedAt. Only an explicit re-read sees it.
    plex = FakePlex([md(1), md(2)])
    s = settings(tmp_path)
    indexer.sync_library(conn, plex, s)
    indexer.index_pending_plex(conn, plex, s)
    plex.downloads.clear()
    st = indexer.reread_subtitles(conn, plex, s, [1])
    assert plex.downloads == [10] and st.indexed == 1 and _status(conn, 1) == (10, "indexed")


def test_reread_leaves_titles_plex_no_longer_has(conn, tmp_path):
    plex = FakePlex([md(1), md(2)])
    s = settings(tmp_path)
    indexer.sync_library(conn, plex, s)
    indexer.index_pending_plex(conn, plex, s)
    del plex.items[2]
    plex.downloads.clear()
    st = indexer.reread_subtitles(conn, plex, s, [1, 2])
    assert (st.indexed, st.failed, st.missing) == (1, 0, 1) and plex.downloads == [10]
    assert _status(conn, 2) == (20, "indexed")


def test_a_vanished_track_is_followed_to_the_new_one(conn, tmp_path):
    # The sidecar was deleted and added again: Plex gave it a new stream id, but kept updatedAt, so the sync
    # didn't refetch. Downloading the old id gets a 404, and the title is read again.
    plex = FakePlex([md(1)])
    s = settings(tmp_path)
    indexer.sync_library(conn, plex, s)
    indexer.index_pending_plex(conn, plex, s)
    plex.items[1] = md(1, streams=[dict(SIDE, id=298473)])
    conn.execute("UPDATE media SET sub_status = 'pending' WHERE rating_key = 1")
    plex.downloads.clear()
    st = indexer.index_pending_plex(conn, plex, s)
    assert plex.downloads == [10, 298473] and (st.indexed, st.failed) == (1, 0)
    assert _status(conn, 1) == (298473, "indexed")

    # gone with no replacement: marked failed, without looping
    plex.items[1] = md(1, streams=[])
    conn.execute("UPDATE media SET sub_status = 'pending' WHERE rating_key = 1")
    st = indexer.index_pending_plex(conn, plex, s)
    assert _status(conn, 1) == (None, "none") and st.failed == 0


def test_nightly_track_check_finds_new_and_failed_tracks(conn, tmp_path):
    plex = FakePlex([md(1), md(2), md(3)])
    s = settings(tmp_path)
    indexer.sync_library(conn, plex, s)
    indexer.index_pending_plex(conn, plex, s)
    assert indexer.check_subtitle_tracks(conn, plex, s) == 0  # nothing changed: nothing stored

    plex.items[1] = md(1, streams=[dict(SIDE, id=555)])  # re-added sidecar, updatedAt unchanged
    plex.items[2] = md(2, streams=[dict(SIDE, id=21, languageCode="hin")])  # ".hi.srt" read as Hindi
    conn.execute("UPDATE media SET sub_status = 'error', sub_error = 'x' WHERE rating_key = 3")
    assert indexer.sync_library(conn, plex, s).fetched == 0  # the normal sync can't see these
    assert indexer.check_subtitle_tracks(conn, plex, s) == 2
    plex.downloads.clear()
    indexer.index_pending_plex(conn, plex, s)
    assert sorted(plex.downloads) == [30, 555]
    assert _status(conn, 1) == (555, "indexed")
    assert _status(conn, 2) == (20, "indexed")  # kept: the lines aren't wiped
    assert indexer.get_kv(conn, "last_track_check") | {"at": 0} == {"at": 0, "changed": 2, "kept": 1}
