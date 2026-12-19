"""Cheap integrity checks on video files (reads a few KB, never the whole file)."""

from __future__ import annotations

from pathlib import Path

SEGMENT, SEEKHEAD, CUES, VOID = 0x18538067, 0x114D9B74, 0x1C53BB6B, 0xEC
UNKNOWN_SIZE = {(1 << (7 * n)) - 1 for n in range(1, 9)}


def _vint(b: bytes, i: int, keep_marker: bool = False) -> tuple[int, int]:
    first = b[i]
    n = 1
    while n <= 8 and not first & (0x80 >> (n - 1)):
        n += 1
    if n > 8:
        raise ValueError("bad EBML vint")
    v = first if keep_marker else first & (0xFF >> n)
    for k in range(1, n):
        v = (v << 8) | b[i + k]
    return v, n


def _element(b: bytes, i: int) -> tuple[int, int, int]:
    """(id, size, offset of data) for the element at i."""
    eid, n = _vint(b, i, keep_marker=True)
    size, m = _vint(b, i + n)
    return eid, size, i + n + m


def mkv_truncation(path: Path, head_bytes: int = 16 * 1024) -> str | None:
    """A user-facing description if this Matroska file is cut short, else None.

    The Segment header records how long the file should be and the SeekHead points at
    elements (usually the Cues seek index) near its end; if those lie past the real end
    of the file, the copy is incomplete. Unparseable files return None (not our call).
    """
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            b = f.read(head_bytes)
        if b[:4] != b"\x1a\x45\xdf\xa3":
            return None
        _, hsize, hdata = _element(b, 0)
        eid, seg_size, seg_start = _element(b, hdata + hsize)
        if eid != SEGMENT:
            return None
        expected = None
        if seg_size not in UNKNOWN_SIZE:
            expected = seg_start + seg_size
        else:
            i = seg_start
            eid, sh_size, i = _element(b, i)
            if eid == SEEKHEAD:
                end, furthest = i + sh_size, 0
                while i < end:
                    _, ssz, j = _element(b, i)
                    i, pos = j + ssz, None
                    while j < i:
                        cid, csz, d = _element(b, j)
                        if cid == 0x53AC:
                            pos = int.from_bytes(b[d:d + csz], "big")
                        j = d + csz
                    if pos is not None:
                        furthest = max(furthest, seg_start + pos)
                expected = furthest or None
        if expected and expected > size:
            share = size / expected
            if share >= 0.995:
                return f"the video file is incomplete (its last {(expected - size) / 1e6:.0f} MB are missing)"
            return f"the video file is incomplete (only {share:.0%} of it is on the server)"
        return None
    except (OSError, ValueError, IndexError):
        return None


def blank_start(path: Path, head_bytes: int = 16 * 1024) -> str | None:
    """A user-facing description if the file begins with nothing but zero bytes, else None.

    No video container starts that way. It's what a download that reserved the file's full size
    but never finished looks like, or a copy that lost its first blocks.
    """
    try:
        with path.open("rb") as f:
            b = f.read(head_bytes)
    except OSError:
        return None
    if b and b.count(0) == len(b):
        return "the video file is damaged or incomplete (its beginning is blank)"
    return None


def check_video(path: Path) -> str | None:
    if problem := blank_start(path):
        return problem
    if path.suffix.lower() in (".mkv", ".mk3d", ".webm"):
        return mkv_truncation(path)
    return None
