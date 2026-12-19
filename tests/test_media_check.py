import asyncio
import shutil

import pytest

from quotegifr import media_check, render


def test_complete_mkv_is_fine(sample_video):
    assert media_check.check_video(sample_video) is None


def test_truncated_mkv_is_detected(sample_video, tmp_path):
    cut = tmp_path / "cut.mkv"
    data = sample_video.read_bytes()
    cut.write_bytes(data[: len(data) // 2])
    msg = media_check.check_video(cut)
    assert msg and "incomplete" in msg and "only 50%" in msg


def test_unknown_size_segment_uses_seekhead(sample_video, tmp_path):
    """Streamed MKVs leave the Segment size unknown; the SeekHead (Cues offset) still reveals a cut."""
    data = bytearray(sample_video.read_bytes())
    i = data.index(bytes.fromhex("18538067")) + 4
    data[i:i + 8] = bytes.fromhex("01ffffffffffffff")  # 8-byte 'unknown size' vint
    full = tmp_path / "unknown.mkv"
    full.write_bytes(bytes(data))
    assert media_check.check_video(full) is None
    cut = tmp_path / "unknown_cut.mkv"
    cut.write_bytes(bytes(data[: len(data) // 2]))
    assert "incomplete" in (media_check.check_video(cut) or "")


def test_non_mkv_and_garbage_are_not_flagged(tmp_path):
    (tmp_path / "a.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 100)
    (tmp_path / "b.mkv").write_bytes(b"not a matroska file")
    (tmp_path / "c.mkv").write_bytes(b"")
    for name in ("a.mp4", "b.mkv", "c.mkv", "missing.mkv"):
        assert media_check.check_video(tmp_path / name) is None


def test_blank_start_is_detected_for_any_container(tmp_path):
    # full size reserved, but the beginning never written (seen in a real library: 28 GB remuxes)
    for name in ("a.mkv", "b.mp4", "c.avi"):
        p = tmp_path / name
        p.write_bytes(b"\x00" * 20000 + b"\x1aE\xdf\xa3 some data later")
        assert "beginning is blank" in media_check.check_video(p)


def test_timeout_is_not_retried_in_software(monkeypatch):
    calls = []

    async def fake_run(cmd, timeout_s):
        calls.append(cmd)
        raise render.RenderTimeout("slow")

    monkeypatch.setattr(render, "_run", fake_run)
    gpu = render.Accel(kind="vaapi", device="/dev/dri/renderD128")
    with pytest.raises(render.RenderTimeout):
        asyncio.run(render._run_with_fallback(lambda a: [a.kind], gpu, 5))
    assert calls == [["vaapi"]]
