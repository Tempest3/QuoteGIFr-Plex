import asyncio
import subprocess

import pytest
from pydantic import ValidationError

from quotegifr import render, subs
from conftest import needs_ffmpeg, SAMPLE_SRT
from quotegifr.config import Settings


def test_recipe_validation():
    with pytest.raises(ValidationError):
        render.Recipe(media_key=1, start_ms=5000, end_ms=4000)
    with pytest.raises(ValidationError):
        render.Recipe(media_key=1, start_ms=0, end_ms=1000, width=1920)
    r = render.Recipe(media_key=1, start_ms=0, end_ms=10_001)
    with pytest.raises(ValueError, match="limit"):
        r.check_limits(10_000, None)
    r = render.Recipe(media_key=1, start_ms=0, end_ms=10_000)
    r.check_limits(10_000, 60_000)
    with pytest.raises(ValueError, match="end of the video"):
        r.check_limits(10_000, 5_000)


def test_output_size_handles_anamorphic():
    dvd = render.VideoInfo(720, 480, 32 / 27, False, None)  # 16:9 NTSC DVD
    assert render.output_size(dvd, 480) == (480, 270)


def test_hdr_adds_tonemap():
    hdr = render.VideoInfo(3840, 2160, 1.0, True, None)
    chain = render.video_filters(hdr, 480, 12, None, None)
    assert any(f.startswith("tonemap=") for f in chain)


@needs_ffmpeg
@pytest.mark.parametrize("fmt,magic", [("gif", b"GIF89a"), ("webp", b"RIFF"), ("mp4", None)])
def test_render_clip_end_to_end(tmp_path, sample_video, fmt, magic):
    lines = subs.parse(SAMPLE_SRT, fmt="srt")
    recipe = render.Recipe(
        media_key=1, start_ms=1500, end_ms=5500, fmt=fmt, width=320, fps=10,
        captions=[render.CaptionIn(start_ms=ln.start_ms, end_ms=ln.end_ms, text=ln.text) for ln in lines],
    )
    out = tmp_path / f"clip.{fmt}"
    size = asyncio.run(render.render_clip(
        sample_video, recipe, out, tmp_path / "work", Settings().fonts_dir, max_clip_ms=10_000))
    assert size == out.stat().st_size > 1000
    head = out.read_bytes()[:12]
    if magic:
        assert head.startswith(magic)
    else:
        assert head[4:8] == b"ftyp"
    if fmt == "webp":
        # Older ffmpeg (e.g. Ubuntu 24.04's 6.1) can write but not decode animated WebP.
        data = out.read_bytes()
        assert data[8:12] == b"WEBP" and b"ANIM" in data[:64]
        w = int.from_bytes(data[data.index(b"VP8X") + 12:][:3], "little") + 1
        h = int.from_bytes(data[data.index(b"VP8X") + 15:][:3], "little") + 1
        assert (w, h) == (320, 180)
        return
    info = render.probe(out)
    assert (info.width, info.height) == (320, 180)
    if fmt != "gif":
        return
    frames = subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0",
         "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(out)],
        capture_output=True, text=True, check=True).stdout.strip()
    assert int(frames) == 40  # 4 s at 10 fps


@needs_ffmpeg
def test_render_rejects_clip_past_end(tmp_path, sample_video):
    recipe = render.Recipe(media_key=1, start_ms=4000, end_ms=9000)
    with pytest.raises(ValueError, match="end of the video"):
        asyncio.run(render.render_clip(sample_video, recipe, tmp_path / "x.gif", tmp_path / "w",
                                       Settings().fonts_dir))


@needs_ffmpeg
def test_thumbnail(tmp_path, sample_video):
    out = tmp_path / "t.jpg"
    asyncio.run(render.thumbnail(sample_video, 2500, 320, out))
    assert out.read_bytes()[:2] == b"\xff\xd8"
