from quotegifr import index, subs
from conftest import SAMPLE_SRT


def _seed(conn):
    conn.execute("INSERT INTO media (rating_key, kind, title, year) VALUES (1, 'movie', 'Robot Movie', 1984)")
    conn.execute("INSERT INTO media (rating_key, kind, title, show_key, show_title, season, episode)"
                 " VALUES (2, 'episode', 'Pilot', 10, 'Some Show', 1, 1)")
    index.replace_lines(conn, 1, subs.parse(SAMPLE_SRT, fmt="srt"))
    index.replace_lines(conn, 2, [subs.Line(0, 0, 1000, "I'll be right back, honey.")])


def test_to_fts_query_is_safe():
    assert index.to_fts_query('"i\'ll be" back', prefix=True) == '"i\'ll be" "back"*'
    assert index.to_fts_query('"i\'ll be" back') == '"i\'ll be" "back"'
    assert index.to_fts_query("NEAR( OR *") == '"NEAR" "OR"'
    assert index.to_fts_query('   "" ') is None


def test_search_phrase_and_labels(conn):
    _seed(conn)
    hits = index.search(conn, '"be back"')
    assert {h.media_key for h in hits} == {1}
    assert hits[0].label == "Robot Movie (1984)"
    assert "\x02" in hits[0].snippet
    hits = index.search(conn, "back")
    assert {h.media_key for h in hits} == {1, 2}
    ep = next(h for h in hits if h.media_key == 2)
    assert ep.label == "Some Show — S01E01 — Pilot"


def test_search_filters_and_prefix(conn):
    _seed(conn)
    assert [h.media_key for h in index.search(conn, "vis", media_key=1, prefix=True)] == [1]
    assert index.search(conn, "vis", media_key=1) == []
    assert index.search(conn, "back", show_key=10)[0].media_key == 2


def test_reindex_replaces_and_updates_fts(conn):
    _seed(conn)
    index.replace_lines(conn, 1, [subs.Line(0, 0, 500, "Totally new line")])
    assert index.search(conn, "vista") == []
    assert len(index.search(conn, "totally")) == 1
    assert conn.execute("SELECT sub_status FROM media WHERE rating_key = 1").fetchone()[0] == "indexed"


def test_context_and_lines_between(conn):
    _seed(conn)
    assert [ln.idx for ln in index.context(conn, 1, 1, before=5, after=5)] == [0, 1, 2, 3]
    assert [ln.idx for ln in index.lines_between(conn, 1, 1900, 5100)] == [1, 2, 3]


def test_delete_media_cascades(conn):
    _seed(conn)
    with conn:
        conn.execute("DELETE FROM media WHERE rating_key = 1")
    assert index.search(conn, "vista") == []
