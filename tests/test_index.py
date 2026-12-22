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


def test_unfinished_last_word_keeps_the_phrase_tier(conn):
    _seed(conn)
    hits = index.search(conn, "hasta la v", media_key=1, prefix=True)
    assert hits and not hits[0].loose
    assert index.to_fts_query('back "i\'ll be"', prefix=True) == '"i\'ll be" "back"'  # only a word at the end
    assert index.search(conn, "back", show_key=10, season=2) == []
    assert index.search(conn, "back", media_key=999) == []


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


def test_results_in_natural_order_with_phrase_tier(conn):
    rows = [  # (key, show, season, episode)
        (21, 2, 1), (22, 1, 3), (23, 1, 1), (24, 1, 2),
    ]
    for key, season, ep in rows:
        conn.execute("INSERT INTO media (rating_key, kind, title, show_key, show_title, season, episode)"
                     " VALUES (?, 'episode', 'x', 50, 'Show', ?, ?)", (key, season, ep))
    conn.execute("INSERT INTO media (rating_key, kind, title, year) VALUES (30, 'movie', 'Another Movie', 1999)")
    index.replace_lines(conn, 21, [subs.Line(0, 9000, 9500, "Make it so.")])
    index.replace_lines(conn, 22, [subs.Line(0, 1000, 1500, "So, make it quick."),        # words, not phrase
                                   subs.Line(1, 5000, 5500, "We must make it so, now.")])
    index.replace_lines(conn, 23, [subs.Line(0, 7000, 7500, "Make it so, Number One."),
                                   subs.Line(1, 2000, 2500, "Make it so.")])
    index.replace_lines(conn, 24, [subs.Line(0, 3000, 3500, "make IT so")])
    index.replace_lines(conn, 30, [subs.Line(0, 100, 200, "Just make it so!")])

    def order(q, **kw):
        return [(h.media_key, h.start_ms) for h in index.search(conn, q, **kw)]

    # phrase matches first (alphabetical title, then S/E/time), then the loose match
    assert order("make it so") == [(30, 100), (23, 2000), (23, 7000), (24, 3000), (22, 5000), (21, 9000),
                                   (22, 1000)]
    assert [h.loose for h in index.search(conn, "make it so")] == [0, 0, 0, 0, 0, 0, 1]
    # a quoted phrase is a single tier: purely natural order
    assert order('"make it so"', show_key=50) == [(23, 2000), (23, 7000), (24, 3000), (22, 5000), (21, 9000)]
    # single word: natural order within a season
    assert order("make", show_key=50, season=1) == [(23, 2000), (23, 7000), (24, 3000), (22, 1000), (22, 5000)]
