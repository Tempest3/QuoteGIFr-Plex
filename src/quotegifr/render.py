"""ffmpeg-based rendering: GIF / MP4 / animated WebP clips and scrubber thumbnails."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from .subs import Caption, build_clip_ass

WIDTHS = (320, 480, 640)
FPS = (10, 12, 15)
Format = Literal["gif", "mp4", "webp"]


class RenderError(RuntimeError):
    pass


class CaptionIn(BaseModel):
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)
    text: str = Field(max_length=200)


class Recipe(BaseModel):
    """Everything needed to (re)produce a clip. Stored as JSON on the render row."""

    media_key: int
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)
    captions: list[CaptionIn] = Field(default_factory=list, max_length=40)
    burn_captions: bool = True
    width: int = 480
    fps: int = 12
    fmt: Format = "gif"

    @model_validator(mode="after")
    def _check(self) -> "Recipe":
        if self.end_ms <= self.start_ms:
            raise ValueError("end must be after start")
        if self.width not in WIDTHS:
            raise ValueError(f"width must be one of {WIDTHS}")
        if self.fps not in FPS:
            raise ValueError(f"fps must be one of {FPS}")
        return self

    @property
    def duration_ms(self) -> int:
        return self.end_ms - self.start_ms

    def check_limits(self, max_clip_ms: int, media_duration_ms: int | None) -> None:
        if self.duration_ms > max_clip_ms:
            raise ValueError(f"clip is {self.duration_ms / 1000:.2f}s; the limit is {max_clip_ms / 1000:.0f}s")
        if media_duration_ms and self.end_ms > media_duration_ms:
            raise ValueError("clip ends after the end of the video")


# --- probing -----------------------------------------------------------------

@dataclass(frozen=True)
class VideoInfo:
    width: int
    height: int
    sar: float
    hdr: bool
    duration_ms: int | None

    @property
    def display_aspect(self) -> float:
        return self.width * self.sar / self.height


def probe(path: Path | str) -> VideoInfo:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "V:0",
         "-show_entries", "stream=width,height,sample_aspect_ratio,color_transfer:format=duration",
         "-of", "json", str(path)],
        capture_output=True, text=True, timeout=30,
    )
    if out.returncode != 0:
        raise RenderError(f"ffprobe failed: {out.stderr.strip()[-500:]}")
    data = json.loads(out.stdout)
    if not data.get("streams"):
        raise RenderError("no video stream")
    s = data["streams"][0]
    sar = 1.0
    if (r := s.get("sample_aspect_ratio")) and ":" in r:
        num, den = (int(x) for x in r.split(":"))
        if num > 0 and den > 0:
            sar = num / den
    dur = data.get("format", {}).get("duration")
    return VideoInfo(
        width=int(s["width"]),
        height=int(s["height"]),
        sar=sar,
        hdr=s.get("color_transfer") in ("smpte2084", "arib-std-b67"),
        duration_ms=int(float(dur) * 1000) if dur else None,
    )


@lru_cache
def h264_encoder() -> str:
    out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    for enc in ("libx264", "libopenh264"):
        if f" {enc} " in out:
            return enc
    return "mpeg4"


# --- command building ----------------------------------------------------------

def _esc(value: str) -> str:
    """Escape a value for use inside an ffmpeg filtergraph option."""
    for ch in ("\\", ":", "'", "[", "]", ",", ";"):
        value = value.replace(ch, "\\" + ch)
    return value


def output_size(info: VideoInfo, width: int) -> tuple[int, int]:
    height = round(width / info.display_aspect / 2) * 2
    return width, max(2, height)


def video_filters(info: VideoInfo, width: int, fps: int | None, ass_path: Path | None, fonts_dir: Path | None) -> list[str]:
    chain: list[str] = []
    if info.hdr:
        chain += [
            "zscale=t=linear:npl=100", "format=gbrpf32le", "zscale=p=bt709",
            "tonemap=tonemap=hable:desat=0", "zscale=t=bt709:m=bt709:r=tv", "format=yuv420p",
        ]
    if fps:
        chain.append(f"fps={fps}")
    w, h = output_size(info, width)
    chain += [f"scale={w}:{h}:flags=lanczos", "setsar=1"]
    if ass_path is not None:
        sub = f"subtitles=filename={_esc(str(ass_path))}"
        if fonts_dir is not None:
            sub += f":fontsdir={_esc(str(fonts_dir))}"
        chain.append(sub)
    return chain


def build_command(
    src: Path, recipe: Recipe, info: VideoInfo, out: Path,
    ass_path: Path | None = None, fonts_dir: Path | None = None,
) -> list[str]:
    chain = ",".join(video_filters(info, recipe.width, recipe.fps, ass_path, fonts_dir))
    cmd = [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
        "-ss", f"{recipe.start_ms / 1000:.3f}", "-t", f"{recipe.duration_ms / 1000:.3f}",
        "-i", str(src),
    ]
    if recipe.fmt == "gif":
        graph = (f"[0:V:0]{chain},split[a][b];[a]palettegen=stats_mode=diff[p];"
                 "[b][p]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle[v]")
        cmd += ["-filter_complex", graph, "-map", "[v]", "-an", "-sn", "-dn", "-loop", "0", "-f", "gif"]
    elif recipe.fmt == "mp4":
        cmd += ["-filter_complex", f"[0:V:0]{chain},format=yuv420p[v]", "-map", "[v]", "-an", "-sn", "-dn"]
        enc = h264_encoder()
        cmd += ["-c:v", enc]
        cmd += ["-preset", "veryfast", "-crf", "23"] if enc == "libx264" else ["-b:v", "1M"]
        cmd += ["-movflags", "+faststart", "-f", "mp4"]
    else:  # webp
        cmd += ["-filter_complex", f"[0:V:0]{chain}[v]", "-map", "[v]", "-an", "-sn", "-dn",
                "-c:v", "libwebp_anim", "-lossless", "0", "-q:v", "70", "-loop", "0", "-f", "webp"]
    cmd.append(str(out))
    return cmd


def _wrap_low_priority(cmd: list[str]) -> list[str]:
    prefix = []
    if shutil.which("ionice"):
        prefix += ["ionice", "-c", "2", "-n", "7"]
    if shutil.which("nice"):
        prefix += ["nice", "-n", "10"]
    return prefix + cmd


async def _run(cmd: list[str], timeout_s: int) -> None:
    proc = await asyncio.create_subprocess_exec(
        *_wrap_low_priority(cmd), stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout_s)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise RenderError(f"ffmpeg timed out after {timeout_s}s")
    if proc.returncode != 0:
        raise RenderError(f"ffmpeg failed: {err.decode(errors='replace').strip()[-800:]}")


async def render_clip(
    src: Path, recipe: Recipe, out: Path, work_dir: Path, fonts_dir: Path,
    max_clip_ms: int = 10_000, timeout_s: int = 90,
) -> int:
    """Render recipe from src into out (written atomically). Returns output size in bytes."""
    info = await asyncio.to_thread(probe, src)
    recipe.check_limits(max_clip_ms, info.duration_ms)
    work_dir.mkdir(parents=True, exist_ok=True)
    ass_path = None
    if recipe.burn_captions and recipe.captions:
        w, h = output_size(info, recipe.width)
        ass_path = work_dir / "clip.ass"
        caps = [Caption(c.start_ms, c.end_ms, c.text) for c in recipe.captions]
        ass_path.write_text(build_clip_ass(caps, recipe.start_ms, recipe.end_ms, w, h), encoding="utf-8")
    tmp_out = work_dir / f"out.{recipe.fmt}"
    await _run(build_command(src, recipe, info, tmp_out, ass_path, fonts_dir), timeout_s)
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(tmp_out, out)
    return out.stat().st_size


async def thumbnail(src: Path, t_ms: int, width: int, out: Path, timeout_s: int = 30) -> None:
    info = await asyncio.to_thread(probe, src)
    chain = ",".join(video_filters(info, width, None, None, None))
    tmp = out.with_suffix(".part.jpg")
    await _run([
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
        "-ss", f"{t_ms / 1000:.3f}", "-i", str(src),
        "-map", "0:V:0", "-frames:v", "1", "-vf", chain, "-q:v", "4", str(tmp),
    ], timeout_s)
    tmp.replace(out)
