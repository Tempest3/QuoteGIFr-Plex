from quotegifr import subs
from conftest import SAMPLE_SRT


def test_parse_cleans_sdh_html_and_music():
    lines = subs.parse(SAMPLE_SRT, fmt="srt")
    assert [ln.text for ln in lines] == [
        "Where's the remote?",
        "I'll be back.",
        "la la la",  # lyrics stay searchable; only the note symbols go
        "- Hasta la vista.\n- Baby.",
    ]
    assert [ln.idx for ln in lines] == [0, 1, 2, 3]
    assert lines[1].start_ms == 2000 and lines[1].end_ms == 3500


def test_parse_keeps_sdh_when_asked():
    lines = subs.parse(SAMPLE_SRT, fmt="srt", strip_sdh=False)
    assert "[DOOR SLAMS]\nJOHN: I'll be back." in [ln.text for ln in lines]


def test_lf_only_and_cp1252(tmp_path):
    p = tmp_path / "x.srt"
    p.write_bytes("1\n00:00:01,000 --> 00:00:02,000\nCaf\xe9 au lait\n".encode("cp1252"))
    assert subs.load(p)[0].text == "Café au lait"


def test_sanitize_caption_blocks_ass_overrides():
    assert subs.sanitize_caption(r"{\pos(0,0)}hi\N") == "(/pos(0,0))hi/N"


def test_clip_ass_shifts_and_clips_times():
    caps = [subs.Caption(1000, 3000, "a"), subs.Caption(4000, 9000, "b"), subs.Caption(20000, 21000, "gone")]
    ass = subs.build_clip_ass(caps, clip_start_ms=2000, clip_end_ms=6000, width=480, height=270)
    events = [ln for ln in ass.splitlines() if ln.startswith("Dialogue:")]
    assert len(events) == 2
    assert "0:00:00.00,0:00:01.00" in events[0]
    assert "0:00:02.00,0:00:04.00" in events[1]
    assert "PlayResX: 480" in ass


def test_caption_sizes_follow_width_and_are_capped_by_height():
    assert [subs.caption_px(480, 270, k) for k in "sml"] == [31, 36, 43]
    assert [subs.caption_px(480, 200, k) for k in "sml"] == [26, 32, 38]  # 2.39:1, capped by height
    ass = subs.build_clip_ass([subs.Caption(0, 1000, "a")], 0, 1000, 480, 270, size_name="l")
    assert "Style: Default,Anton,43," in ass


def test_multiline_sdh_cue_is_removed():
    assert subs.clean_text("[ Bongo Drums,\nBullet Ricochets ]") == ""
    assert subs.clean_text("(GASPS\nLOUDLY) What?") == "What?"


def test_rows_and_their_estimated_times():
    assert subs.split_rows("- Hasta la vista.\n- Baby.") == ["- Hasta la vista.", "- Baby."]
    assert subs.split_rows("one row") == ["one row"]
    # time is shared by characters: 17 + 7 characters over 900 ms
    assert subs.row_times(5000, 5900, ["- Hasta la vista.", "- Baby."]) == [(5000, 5638), (5638, 5900)]
