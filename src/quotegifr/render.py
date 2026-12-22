"""ffmpeg-based rendering: GIF / MP4 / animated WebP clips and scrubber thumbnails."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from .subs import Caption, build_clip_ass

log = logging.getLogger(__name__)

WIDTHS = (320, 480, 640)
FPS = (10, 12, 15)
Format = Literal["gif", "mp4", "webp"]


class RenderError(RuntimeError):
    pass


class RenderTimeout(RenderError):
    """ffmpeg ran past its time limit."""


class CaptionIn(BaseModel):
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)
    text: str = Field(max_length=200)
    idx: int | None = None  # source subtitle line, so the editor can restore edits


class Recipe(BaseModel):
    """Everything needed to (re)produce a clip. Stored as JSON on the render row."""

    media_key: int
    start_ms: int = Field(ge=0)
    end_ms: int = Field(ge=0)
    captions: list[CaptionIn] = Field(default_factory=list, max_length=40)
    burn_captions: bool = True
    caption_size: Literal["s", "m", "l"] = "m"
    width: int = 480
    fps: int = 12
    fmt: Format = "gif"
    # Subtitle line range the clip was built from, and the first row of the first line and the last row of the last
    # line; lets the editor reopen it. Not used for rendering.
    source_lines: tuple[int, int] | None = None
    source_rows: tuple[int, int] | None = None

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
    transfer: str | None = None   # smpte2084 (PQ) / arib-std-b67 (HLG) / ...
    ten_bit: bool = False
    dv_profile: int | None = None  # Dolby Vision profile; 5 has no HDR10 base layer

    @property
    def display_aspect(self) -> float:
        return self.width * self.sar / self.height


def probe(path: Path | str) -> VideoInfo:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "V:0",
         "-show_entries",
         "stream=width,height,sample_aspect_ratio,color_transfer,pix_fmt,bits_per_raw_sample"
         ":stream_side_data=dv_profile:format=duration",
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
    dv = next((sd.get("dv_profile") for sd in s.get("side_data_list", []) if "dv_profile" in sd), None)
    transfer = s.get("color_transfer")
    pix = s.get("pix_fmt") or ""
    return VideoInfo(
        width=int(s["width"]),
        height=int(s["height"]),
        sar=sar,
        hdr=transfer in HDR_TRANSFERS or dv is not None,
        duration_ms=int(float(dur) * 1000) if dur else None,
        transfer=transfer,
        ten_bit=any(b in pix for b in ("10", "12")) or str(s.get("bits_per_raw_sample")) in ("10", "12"),
        dv_profile=int(dv) if dv is not None else None,
    )


HDR_TRANSFERS = ("smpte2084", "arib-std-b67")


def colour_warning(info: VideoInfo) -> str | None:
    """A known colour problem with this source, in words for the editor, or None."""
    if info.dv_profile == 5:
        return ("This video is Dolby Vision profile 5, which QuoteGIFr can't convert correctly: "
                "clips will have a green or purple tint.")
    return None


@dataclass(frozen=True)
class Accel:
    """How ffmpeg decodes and scales. kind='vaapi' uses the GPU (Intel Arc/iGPU, AMD)."""

    kind: str = "none"
    device: str | None = None
    threads: int = 4

    def input_args(self) -> list[str]:
        args = ["-threads", str(self.threads)]
        if self.kind == "vaapi":
            args += ["-hwaccel", "vaapi", "-hwaccel_device", self.device or "/dev/dri/renderD128",
                     "-hwaccel_output_format", "vaapi"]
        return args


SOFTWARE = Accel()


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


# Bump when the look of frames changes (e.g. tone mapping), so cached editor frames and previews are made again.
LOOK = "m"


def tonemap_filters(info: VideoInfo) -> list[str]:
    """HDR -> SDR (BT.709). Input colour properties are stated explicitly because
    they are lost after GPU scaling/hwdownload. Runs at output size, so it is cheap.

    Mobius, not Hable: Hable crushed dark scenes (Attack of the Clones at night was nearly black); Mobius keeps
    everything below its knee as is and only rolls off the highlights."""
    tin = "arib-std-b67" if info.transfer == "arib-std-b67" else "smpte2084"
    return [
        f"zscale=tin={tin}:min=bt2020nc:pin=bt2020:rin=tv:t=linear:npl=100",
        "format=gbrpf32le", "zscale=p=bt709", "tonemap=tonemap=mobius:param=0.3:desat=0",
        "zscale=t=bt709:m=bt709:r=tv", "format=yuv420p",
    ]


def video_filters(
    info: VideoInfo, width: int, fps: int | None, ass_path: Path | None, fonts_dir: Path | None,
    accel: Accel = SOFTWARE,
) -> list[str]:
    """Order matters for CPU cost: drop frames (fps) and shrink first, then do
    per-pixel work (tone mapping, subtitles) on the small frames."""
    w, h = output_size(info, width)
    chain: list[str] = []
    if fps:
        chain.append(f"fps={fps}")
    if accel.kind == "vaapi":
        fmt = "p010" if info.ten_bit or info.hdr else "nv12"
        chain += [f"scale_vaapi=w={w}:h={h}:format={fmt}", "hwdownload", f"format={fmt}{'le' if fmt == 'p010' else ''}"]
    else:
        chain.append(f"scale={w}:{h}:flags={'bicubic' if info.hdr else 'lanczos'}")
    if info.hdr:
        chain += tonemap_filters(info)
    chain.append("setsar=1")
    if ass_path is not None:
        sub = f"subtitles=filename={_esc(str(ass_path))}"
        if fonts_dir is not None:
            sub += f":fontsdir={_esc(str(fonts_dir))}"
        chain.append(sub)
    return chain


def build_command(
    src: Path, recipe: Recipe, info: VideoInfo, out: Path,
    ass_path: Path | None = None, fonts_dir: Path | None = None, accel: Accel = SOFTWARE,
) -> list[str]:
    chain = ",".join(video_filters(info, recipe.width, recipe.fps, ass_path, fonts_dir, accel))
    cmd = [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", *accel.input_args(),
        "-ss", f"{recipe.start_ms / 1000:.3f}", "-t", f"{recipe.duration_ms / 1000:.3f}",
        "-i", str(src), "-filter_threads", str(accel.threads),
    ]
    if recipe.fmt == "gif":
        # The palette comes from every pixel of every frame: with stats_mode=diff, a caption that stays put
        # never counted, so its white had no palette entry and came out tinted.
        graph = (f"[0:V:0]{chain},split[a][b];[a]palettegen=max_colors=128:stats_mode=full[p];"
                 "[b][p]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle[v]")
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
        raise RenderTimeout(f"reading the video took longer than {timeout_s}s; the file may be damaged or very slow to seek")
    if proc.returncode != 0:
        raise RenderError(f"ffmpeg failed: {err.decode(errors='replace').strip()[-800:]}")


async def _run_with_fallback(make_cmd, accel: Accel, timeout_s: int) -> Accel:
    """Run with GPU decoding; if that fails (unsupported codec, driver issue), retry in software.
    Returns the Accel that worked."""
    try:
        await _run(make_cmd(accel), timeout_s)
        return accel
    except RenderTimeout:
        raise  # slow I/O, not a GPU problem: retrying in software would only double the wait
    except RenderError as e:
        if accel.kind == "none":
            raise
        log.warning("GPU (%s) render failed, retrying in software: %s", accel.kind, str(e)[-300:])
        sw = Accel(threads=accel.threads)
        await _run(make_cmd(sw), timeout_s)
        return sw


async def render_clip(
    src: Path, recipe: Recipe, out: Path, work_dir: Path, fonts_dir: Path,
    max_clip_ms: int = 10_000, timeout_s: int = 90, accel: Accel = SOFTWARE,
) -> int:
    """Render recipe from src into out (written atomically). Returns output size in bytes."""
    info = await asyncio.to_thread(probe, src)
    recipe.check_limits(max_clip_ms, info.duration_ms)
    if info.dv_profile == 5:
        log.warning("%s is Dolby Vision profile 5 (no HDR10 base layer); colours will be off", src.name)
    work_dir.mkdir(parents=True, exist_ok=True)
    ass_path = None
    if recipe.burn_captions and recipe.captions:
        w, h = output_size(info, recipe.width)
        ass_path = work_dir / "clip.ass"
        caps = [Caption(c.start_ms, c.end_ms, c.text) for c in recipe.captions]
        ass_path.write_text(build_clip_ass(caps, recipe.start_ms, recipe.end_ms, w, h,
                                                  size_name=recipe.caption_size), encoding="utf-8")
    tmp_out = work_dir / f"out.{recipe.fmt}"
    await _run_with_fallback(
        lambda a: build_command(src, recipe, info, tmp_out, ass_path, fonts_dir, a), accel, timeout_s)
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(tmp_out, out)
    return out.stat().st_size


async def thumbnail(src: Path, t_ms: int, width: int, out: Path, timeout_s: int = 20,
                    accel: Accel = SOFTWARE) -> None:
    info = await asyncio.to_thread(probe, src)
    tmp = out.with_suffix(".part.jpg")

    def cmd(a: Accel) -> list[str]:
        chain = ",".join(video_filters(info, width, None, None, None, a))
        return ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", *a.input_args(),
                "-ss", f"{t_ms / 1000:.3f}", "-i", str(src),
                "-map", "0:V:0", "-frames:v", "1", "-vf", chain, "-q:v", "4", str(tmp)]

    await _run_with_fallback(cmd, accel, timeout_s)
    tmp.replace(out)


STRIP_STEP_MS = 250   # one filmstrip thumbnail every quarter second
STRIP_WIDTH = 400     # thumbnail width: they fill the big pictures during a drag, so they must be sharp
STRIP_COLS = 8        # laid out in rows of 8 (one long row would be too wide for some browsers to decode)


async def filmstrip(src: Path, start_ms: int, count: int, out: Path, timeout_s: int = 30,
                    accel: Accel = SOFTWARE) -> None:
    """`count` small frames from start_ms, one every STRIP_STEP_MS, in rows of STRIP_COLS in one JPEG. The editor's trimmer
    shows them while a handle is dragged, so dragging needs no requests."""
    info = await asyncio.to_thread(probe, src)
    tmp = out.with_suffix(".part.jpg")

    def cmd(a: Accel) -> list[str]:
        chain = video_filters(info, STRIP_WIDTH, None, None, None, a)
        chain = [f"fps={1000 // STRIP_STEP_MS}:round=down", *chain, f"tile={STRIP_COLS}x{-(-count // STRIP_COLS)}"]
        return ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y", *a.input_args(),
                "-ss", f"{start_ms / 1000:.3f}", "-t", f"{count * STRIP_STEP_MS / 1000:.3f}", "-i", str(src),
                "-map", "0:V:0", "-vf", ",".join(chain), "-frames:v", "1", "-q:v", "5", str(tmp)]

    await _run_with_fallback(cmd, accel, timeout_s)
    tmp.replace(out)


def detect_accel(setting: str, device: str, threads: int) -> Accel:
    """HWACCEL=auto|vaapi|none. 'auto' uses VAAPI when the render node is accessible."""
    setting = setting.lower()
    if setting == "none":
        return Accel(threads=threads)
    usable = os.path.exists(device) and os.access(device, os.R_OK | os.W_OK)
    if setting == "vaapi" or (setting == "auto" and usable):
        if not usable:
            log.warning("HWACCEL=vaapi but %s is not accessible; GPU renders will fall back to software", device)
        return Accel("vaapi", device, threads)
    return Accel(threads=threads)
