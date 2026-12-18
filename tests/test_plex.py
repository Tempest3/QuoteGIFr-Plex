from quotegifr.plex import Item, choose_subtitle, lang_matches


def st(id, codec="srt", lang="eng", tag="en", key=None, hi=False, forced=False, title=None, index=2):
    return {"streamType": 3, "id": id, "codec": codec, "languageCode": lang, "languageTag": tag,
            "key": key, "hearingImpaired": hi, "forced": forced, "title": title, "index": index}


def test_prefers_sidecar_then_non_sdh():
    streams = [
        {"streamType": 1, "id": 1},
        st(10, hi=True, key="/library/streams/10"),
        st(11),                                     # embedded plain
        st(12, key="/library/streams/12"),          # sidecar plain  <- best
    ]
    c = choose_subtitle(streams, ["en"])
    assert (c.stream_id, c.source, c.hearing_impaired) == (12, "plex", False)


def test_sdh_sidecar_beats_embedded():
    c = choose_subtitle([st(11), st(10, hi=True, key="/k")], ["en"])
    assert (c.stream_id, c.source) == (10, "plex")


def test_skips_forced_image_and_other_languages():
    streams = [st(1, forced=True, key="/k"), st(2, codec="pgs"), st(3, lang="fra", tag="fr", key="/k"),
               st(4, title="Signs & Songs", key="/k"), st(5, codec="eia_608")]
    assert choose_subtitle(streams, ["en"]) is None
    assert choose_subtitle(streams, ["en", "fr"]).stream_id == 3


def test_embedded_keeps_stream_index():
    c = choose_subtitle([st(7, codec="ass", index=4)], ["eng"])
    assert (c.source, c.stream_index, c.codec) == ("embedded", 4, "ass")


def test_lang_matches_variants():
    assert lang_matches({"languageCode": "deu"}, "de")
    assert lang_matches({"languageCode": "ger"}, "de")
    assert lang_matches({"languageTag": "pt-BR", "languageCode": "por"}, "pt")
    assert not lang_matches({"languageCode": "eng"}, "es")


def test_item_from_episode_metadata():
    md = {"ratingKey": "5598", "type": "episode", "title": "Part One", "grandparentRatingKey": "5500",
          "grandparentTitle": "Ahsoka", "parentRatingKey": "5510", "parentIndex": 1, "index": 1, "duration": 3283584, "updatedAt": 99,
          "Media": [{"Part": [{"file": "/data/tv/a.mkv", "size": 5, "Stream": [st(1)]}]}]}
    it = Item.from_metadata(md, 2)
    assert (it.rating_key, it.show_title, it.season_key, it.season, it.episode, it.file_path, it.library_id) == \
        (5598, "Ahsoka", 5510, 1, 1, "/data/tv/a.mkv", 2)
