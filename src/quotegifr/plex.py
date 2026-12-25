"""Thin Plex Media Server client (JSON API over httpx) and subtitle-track selection."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterator

import httpx

TEXT_SUB_CODECS = {"srt", "subrip", "ass", "ssa", "mov_text", "webvtt", "vtt", "text"}
# ffmpeg output format per codec when extracting embedded tracks
EXTRACT_FORMAT = {"ass": "ass", "ssa": "ass"}  # everything else -> srt

# Plex reports ISO 639-2 (eng) in languageCode and BCP-47 (en) in languageTag.
_ISO1_TO_2 = {
    "en": "eng", "es": "spa", "fr": "fre", "de": "ger", "it": "ita", "pt": "por", "nl": "dut",
    "ja": "jpn", "ko": "kor", "zh": "chi", "sv": "swe", "no": "nor", "da": "dan", "fi": "fin",
    "pl": "pol", "ru": "rus", "tr": "tur", "cs": "cze", "hu": "hun", "el": "gre", "ro": "rum",
}
_ALT_ISO2 = {"fre": "fra", "ger": "deu", "dut": "nld", "chi": "zho", "cze": "ces", "gre": "ell", "rum": "ron"}


def lang_matches(stream: dict, want: str) -> bool:
    want = want.lower()
    tag = (stream.get("languageTag") or "").lower()
    code = (stream.get("languageCode") or "").lower()
    if tag and (tag == want or tag.split("-")[0] == want):
        return True
    codes = {want}
    if want in _ISO1_TO_2:
        codes.add(_ISO1_TO_2[want])
    codes |= {_ALT_ISO2[c] for c in list(codes) if c in _ALT_ISO2}
    return code in codes


@dataclass(frozen=True)
class SubChoice:
    source: str  # 'plex' (downloadable via /library/streams/{id}) or 'embedded'
    stream_id: int
    stream_index: int | None
    codec: str
    lang: str
    hearing_impaired: bool


def _is_forced_or_signs(st: dict) -> bool:
    if st.get("forced"):
        return True
    title = (st.get("title") or st.get("displayTitle") or "").lower()
    return any(w in title for w in ("forced", "signs", "songs", "commentary"))


def choose_subtitle(streams: list[dict], langs: list[str]) -> SubChoice | None:
    """Best text subtitle track: language order, then sidecar over embedded,
    then regular over SDH. Forced/signs/commentary tracks are never chosen."""
    subs = [s for s in streams if s.get("streamType") == 3]
    for lang in langs:
        cands = [
            s for s in subs
            if (s.get("codec") or "").lower() in TEXT_SUB_CODECS
            and not _is_forced_or_signs(s) and lang_matches(s, lang)
        ]
        if not cands:
            continue
        cands.sort(key=lambda s: (
            0 if s.get("key") else 1,                     # external sidecar (Bazarr) first
            1 if s.get("hearingImpaired") else 0,         # plain before SDH
        ))
        s = cands[0]
        return SubChoice(
            source="plex" if s.get("key") else "embedded",
            stream_id=int(s["id"]),
            stream_index=int(s["index"]) if s.get("index") is not None else None,
            codec=(s.get("codec") or "").lower(),
            lang=lang,
            hearing_impaired=bool(s.get("hearingImpaired")),
        )
    return None


def describe_unusable(streams: list[dict]) -> str:
    codecs = sorted({(s.get("codec") or "?").lower() for s in streams if s.get("streamType") == 3})
    return f"no usable text subtitles (tracks: {', '.join(codecs)})" if codecs else "no subtitles"


@dataclass
class Item:
    """One movie or episode, flattened from Plex metadata."""

    rating_key: int
    kind: str
    library_id: int | None
    title: str
    year: int | None
    show_key: int | None
    show_title: str | None
    season_key: int | None
    season: int | None
    episode: int | None
    file_path: str | None
    file_size: int | None
    duration_ms: int | None
    updated_at: int | None
    streams: list[dict]
    original_title: str | None = None

    @classmethod
    def from_metadata(cls, md: dict, library_id: int | None = None) -> "Item":
        media = (md.get("Media") or [{}])[0]
        part = (media.get("Part") or [{}])[0]
        kind = md.get("type")
        return cls(
            rating_key=int(md["ratingKey"]),
            kind=kind,
            library_id=library_id or _int(md.get("librarySectionID")),
            title=md.get("title") or "",
            year=_int(md.get("year")),
            show_key=_int(md.get("grandparentRatingKey")) if kind == "episode" else None,
            show_title=md.get("grandparentTitle") if kind == "episode" else None,
            season_key=_int(md.get("parentRatingKey")) if kind == "episode" else None,
            season=_int(md.get("parentIndex")) if kind == "episode" else None,
            episode=_int(md.get("index")) if kind == "episode" else None,
            file_path=part.get("file"),
            file_size=_int(part.get("size")),
            duration_ms=_int(md.get("duration") or part.get("duration")),
            updated_at=_int(md.get("updatedAt")),
            streams=part.get("Stream") or [],
            original_title=(md.get("originalTitle") or None) if kind == "movie" else None,
        )


def _int(v: Any) -> int | None:
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None


class PlexClient:
    def __init__(self, url: str, token: str, timeout: float = 60, client: httpx.Client | None = None):
        if not url or not token:
            raise ValueError("PLEX_URL and PLEX_TOKEN must be set")
        self._http = client or httpx.Client(
            base_url=url.rstrip("/"),
            headers={
                "X-Plex-Token": token,
                "Accept": "application/json",
                "X-Plex-Product": "QuoteGIFr",
                "X-Plex-Client-Identifier": "quotegifr-server",
            },
            timeout=timeout,
        )

    def close(self) -> None:
        self._http.close()

    def _get(self, path: str, **params) -> dict:
        r = self._http.get(path, params=params)
        r.raise_for_status()
        return r.json()["MediaContainer"]

    def identity(self) -> dict:
        return self._get("/identity")

    def sections(self) -> list[dict]:
        """Movie and TV libraries only."""
        return [d for d in self._get("/library/sections").get("Directory", []) if d.get("type") in ("movie", "show")]

    def list_items(self, section_id: int, section_type: str, page: int = 500,
                   top_level: bool = False) -> Iterator[dict]:
        """Light listing (no streams) of all movies / all episodes in a section
        (with top_level, shows instead of episodes)."""
        plex_type = 1 if section_type == "movie" else (2 if top_level else 4)
        start = 0
        while True:
            mc = self._get(f"/library/sections/{section_id}/all", type=plex_type,
                           **{"X-Plex-Container-Start": start, "X-Plex-Container-Size": page})
            batch = mc.get("Metadata", [])
            yield from batch
            start += len(batch)
            if not batch or start >= int(mc.get("totalSize", start)):
                return

    def metadata(self, rating_keys: list[int]) -> list[dict]:
        """Full metadata (with streams) for up to ~100 items in one request. Items Plex no longer has are left out."""
        if not rating_keys:
            return []
        try:
            mc = self._get("/library/metadata/" + ",".join(str(k) for k in rating_keys))
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:  # Plex's answer when it has none of them
                return []
            raise
        return mc.get("Metadata", [])

    def photo(self, rating_key: int, width: int, height: int) -> bytes:
        """The item's artwork (poster / season poster / episode still), resized by Plex."""
        r = self._http.get("/photo/:/transcode", headers={"Accept": "image/*"}, params={
            "width": width, "height": height, "minSize": 1, "upscale": 1,
            "url": f"/library/metadata/{int(rating_key)}/thumb",
        })
        r.raise_for_status()
        return r.content

    def download_stream(self, stream_id: int) -> bytes:
        r = self._http.get(f"/library/streams/{stream_id}", headers={"Accept": "*/*"})
        r.raise_for_status()
        return r.content
