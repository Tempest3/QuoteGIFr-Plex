import shutil
import subprocess
from pathlib import Path

import pytest

from quotegifr import db


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    db.migrate(c)
    yield c
    c.close()


needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


@pytest.fixture(scope="session")
def sample_video(tmp_path_factory) -> Path:
    """A 6 s synthetic 640x360 test clip with an embedded SRT track."""
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not installed")
    d = tmp_path_factory.mktemp("media")
    srt = d / "sample.srt"
    srt.write_text(SAMPLE_SRT, encoding="utf-8")
    out = d / "sample.mkv"
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=24:duration=6",
        "-i", str(srt), "-map", "0:v", "-map", "1:s",
        "-c:v", "ffv1", "-c:s", "srt", str(out),
    ], check=True)
    return out


SAMPLE_SRT = """\ufeff1
00:00:00,500 --> 00:00:01,800
<i>Where's the remote?</i>

2
00:00:02,000 --> 00:00:03,500
[DOOR SLAMS]
JOHN: I'll be back.

3
00:00:03,600 --> 00:00:04,900
♪ la la la ♪

4
00:00:05,000 --> 00:00:05,900
- Hasta la vista.
- Baby.
"""
