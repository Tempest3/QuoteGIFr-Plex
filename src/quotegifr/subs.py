"""Subtitle parsing (SRT/ASS/VTT via pysubs2) and per-clip ASS generation."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import pysubs2

ENCODINGS = ("utf-8-sig", "cp1252", "latin-1")

_SDH_BRACKETS = re.compile(r"\[[^\]]*\]|\([^)]*\)")
_SPEAKER = re.compile(r"^\s*(?:-\s*)?[A-Z][A-Z0-9 .'\-]{1,30}:\s+")
_MUSIC = re.compile(r"[♪♫#]+")
_HTML = re.compile(r"</?[a-zA-Z][^>]*>")
_SPACES = re.compile(r"[ \t]+")


@dataclass(frozen=True)
class Line:
    idx: int
    start_ms: int
    end_ms: int
    text: str


def clean_text(text: str, strip_sdh: bool = True) -> str:
    text = _HTML.sub("", text)
    if strip_sdh:
        text = _SDH_BRACKETS.sub("", text)  # cues may span lines: "[ Bongo Drums,\n Ricochets ]"
    out = []
    for row in text.split("\n"):
        if strip_sdh:
            row = _SPEAKER.sub("", row)
            row = _MUSIC.sub("", row)
        row = _SPACES.sub(" ", row).strip()
        if row in ("", "-"):
            continue
        out.append(row)
    return "\n".join(out)


def parse(data: str, fmt: str | None = None, strip_sdh: bool = True) -> list[Line]:
    """Parse subtitle text into ordered, cleaned lines (idx starts at 0)."""
    subs = pysubs2.SSAFile.from_string(data, format_=fmt)
    events = [
        e for e in subs.events
        if not e.is_comment and not e.is_drawing and e.end > e.start
    ]
    events.sort(key=lambda e: (e.start, e.end))
    lines: list[Line] = []
    for e in events:
        text = clean_text(e.plaintext, strip_sdh=strip_sdh)
        if not text:
            continue
        # Collapse exact duplicates that some ASS files layer for styling.
        if lines and lines[-1].text == text and lines[-1].start_ms == e.start:
            continue
        lines.append(Line(len(lines), int(e.start), int(e.end), text))
    return lines


def read_text(path: Path | str) -> str:
    return decode(Path(path).read_bytes())


def decode(raw: bytes) -> str:
    for enc in ENCODINGS:
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise AssertionError("latin-1 never fails")


def load(path: Path | str, strip_sdh: bool = True) -> list[Line]:
    suffix = Path(path).suffix.lower().lstrip(".")
    fmt = {"srt": "srt", "ass": "ass", "ssa": "ssa", "vtt": "vtt"}.get(suffix)
    return parse(read_text(path), fmt=fmt, strip_sdh=strip_sdh)


# --- clip captions -----------------------------------------------------------

@dataclass(frozen=True)
class Caption:
    start_ms: int  # absolute media time
    end_ms: int
    text: str


def split_rows(text: str) -> list[str]:
    """The rows of one subtitle line (a cue), in time order: top to bottom. The unit a clip can start or end on."""
    rows = [r.strip() for r in text.split("\n") if r.strip()]
    return rows or [text.strip()]


def row_times(start_ms: int, end_ms: int, rows: list[str]) -> list[tuple[int, int]]:
    """Estimated (start, end) of each row. A cue is timed as a whole, so its time is shared out in proportion to
    the characters in each row. Kept in step with rowTimes() in static/app.js."""
    weights = [max(1, len(r)) for r in rows]
    total, span, acc, out = sum(weights), end_ms - start_ms, 0, []
    for w in weights:
        a = start_ms + round(span * acc / total)
        acc += w
        out.append((a, start_ms + round(span * acc / total)))
    return out


def sanitize_caption(text: str, max_len: int = 200) -> str:
    """Make user text safe for ASS: no override blocks or escape sequences."""
    text = text.replace("\r", "")[:max_len]
    text = text.replace("{", "(").replace("}", ")").replace("\\", "/")
    return "\n".join(r.strip() for r in text.split("\n") if r.strip())


# Caption text size as (share of output width, cap as share of output height). Clips are mostly seen small
# (a phone, inside a chat), where the width is what limits them, so size follows width; the cap keeps very
# wide films (2.39:1) from being covered by text.
CAPTION_SIZES = {"s": (0.064, 0.13), "m": (0.076, 0.16), "l": (0.09, 0.19)}


def caption_px(width: int, height: int, size: str = "m") -> int:
    fw, fh = CAPTION_SIZES[size]
    return max(14, min(round(width * fw), round(height * fh)))


def build_clip_ass(
    captions: list[Caption],
    clip_start_ms: int,
    clip_end_ms: int,
    width: int,
    height: int,
    font: str = "Anton",
    size_name: str = "m",
) -> str:
    """ASS file for one clip, timed relative to clip start, sized in output pixels."""
    subs = pysubs2.SSAFile()
    subs.info["PlayResX"] = str(width)
    subs.info["PlayResY"] = str(height)
    subs.info["WrapStyle"] = "0"
    subs.info["ScaledBorderAndShadow"] = "yes"
    size = caption_px(width, height, size_name)
    subs.styles["Default"] = pysubs2.SSAStyle(
        fontname=font,
        fontsize=size,
        primarycolor=pysubs2.Color(255, 255, 255, 0),
        outlinecolor=pysubs2.Color(0, 0, 0, 0),
        backcolor=pysubs2.Color(0, 0, 0, 128),
        bold=False,
        outline=max(1.5, size / 14),
        shadow=0,
        alignment=pysubs2.Alignment.BOTTOM_CENTER,
        marginl=round(width * 0.04),
        marginr=round(width * 0.04),
        marginv=round(height * 0.04),
    )
    dur = clip_end_ms - clip_start_ms
    for c in captions:
        start = max(0, c.start_ms - clip_start_ms)
        end = min(dur, c.end_ms - clip_start_ms)
        text = sanitize_caption(c.text)
        if end <= start or not text:
            continue
        subs.events.append(pysubs2.SSAEvent(start=start, end=end, text=text.replace("\n", r"\N")))
    return subs.to_string("ass")
