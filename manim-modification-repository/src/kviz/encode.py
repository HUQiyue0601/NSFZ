"""ffmpeg encoding for transparent clip formats.

Every encoder starts from the *PNG sequence* produced by manim.  Keeping the
alpha-carrying source frames around (instead of asking manim to encode directly)
lets one render fan out to WebM / APNG / PNG-sequence / MOV without re-rendering.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

#: Format -> (extension, human note)
FORMATS: dict[str, str] = {
    "webm": "WebM VP9 with alpha — best for browsers/Electron whiteboards",
    "apng": "Animated PNG with alpha — broad <img> support, larger files",
    "webp": "Animated WebP with alpha — good fallback for image-only hosts",
    "mov": "ProRes 4444 MOV with alpha — for video editors / Keynote",
    "mp4": "H.264 MP4 composited on a solid background (no alpha)",
    "png": "PNG frame sequence + timeline.json — host-driven playback",
}

TRANSPARENT_FORMATS = {"webm", "apng", "webp", "mov", "png"}
OPAQUE_FORMATS = {"mp4"}


class EncodeError(RuntimeError):
    pass


def find_ffmpeg(explicit: str | None = None) -> str | None:
    for candidate in (explicit, "ffmpeg"):
        if not candidate:
            continue
        resolved = shutil.which(candidate)
        if resolved:
            return resolved
        if Path(candidate).is_file():
            return str(Path(candidate))
    for path in (
        Path("C:/ffmpeg/bin/ffmpeg.exe"),
        Path.home() / "ffmpeg" / "bin" / "ffmpeg.exe",
    ):
        if path.exists():
            return str(path)
    return None


@dataclass
class EncodeResult:
    fmt: str
    path: str
    bytes: int
    codec: str | None = None
    note: str = ""

    def to_dict(self) -> dict:
        return {
            "format": self.fmt,
            "path": self.path,
            "bytes": self.bytes,
            "codec": self.codec,
            "note": self.note,
        }


def _run(cmd: list[str], cwd: Path | None = None) -> None:
    try:
        proc = subprocess.run(
            cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
        )
    except OSError as exc:
        raise EncodeError(
            f"cannot run ffmpeg ({cmd[0]}): {exc}; install ffmpeg or pass --ffmpeg"
        ) from exc
    if proc.returncode != 0:
        tail = "\n".join((proc.stderr or proc.stdout or "").splitlines()[-12:])
        raise EncodeError(f"ffmpeg failed ({proc.returncode}):\n{tail}")


def _frame_pattern(frames_dir: Path, first_frame: int) -> str:
    # The sequence is numbered 0000.png, 0001.png, ...; keep the offset explicit
    # so a clip whose manim numbering starts elsewhere still encodes fully.
    return str(frames_dir / "%04d.png").replace("\\", "/")


def _image_input(frames_dir: Path, first_frame: int, fps: int) -> list[str]:
    return [
        "-framerate", str(fps),
        "-start_number", str(first_frame),
        "-i", _frame_pattern(frames_dir, first_frame),
    ]


def encode_webm(
    frames_dir: Path, first_frame: int, fps: int, out: Path, *, crf: int = 32,
    cpu_used: int = 4, ffmpeg: str = "ffmpeg",
) -> EncodeResult:
    _run(
        [
            ffmpeg, "-y", "-loglevel", "error",
            *_image_input(frames_dir, first_frame, fps),
            "-an",
            "-c:v", "libvpx-vp9",
            "-pix_fmt", "yuva420p",
            "-auto-alt-ref", "0",
            "-deadline", "good",
            "-cpu-used", str(cpu_used),
            "-b:v", "0", "-crf", str(crf),
            "-row-mt", "1",
            "-g", "30",
            "-metadata:s:v:0", "alpha_mode=1",
            str(out),
        ]
    )
    return EncodeResult("webm", str(out), out.stat().st_size, "vp9",
                        "VP9 alpha; Chromium/Gecko <video> native")


def encode_apng(
    frames_dir: Path, first_frame: int, fps: int, out: Path, *, compression: int = 7,
    ffmpeg: str = "ffmpeg",
) -> EncodeResult:
    _run(
        [
            ffmpeg, "-y", "-loglevel", "error",
            *_image_input(frames_dir, first_frame, fps),
            "-an",
            "-f", "apng",
            "-c:v", "apng",
            "-pix_fmt", "rgba",
            "-compression_level", str(compression),
            "-plays", "0",
            str(out),
        ]
    )
    return EncodeResult("apng", str(out), out.stat().st_size, "apng",
                        "animated PNG with 8-bit alpha")


def encode_webp(
    frames_dir: Path, first_frame: int, fps: int, out: Path, *, quality: int = 80,
    ffmpeg: str = "ffmpeg",
) -> EncodeResult:
    _run(
        [
            ffmpeg, "-y", "-loglevel", "error",
            *_image_input(frames_dir, first_frame, fps),
            "-an",
            "-c:v", "libwebp_anim",
            "-pix_fmt", "yuva420p",
            "-lossless", "0",
            "-q:v", str(quality),
            "-loop", "0",
            str(out),
        ]
    )
    return EncodeResult("webp", str(out), out.stat().st_size, "webp",
                        "animated WebP with alpha")


def encode_mov(
    frames_dir: Path, first_frame: int, fps: int, out: Path, *, ffmpeg: str = "ffmpeg"
) -> EncodeResult:
    _run(
        [
            ffmpeg, "-y", "-loglevel", "error",
            *_image_input(frames_dir, first_frame, fps),
            "-an",
            "-c:v", "prores_ks",
            "-profile:v", "4444",
            "-pix_fmt", "yuva444p10le",
            "-vendor", "apl0",
            str(out),
        ]
    )
    return EncodeResult("mov", str(out), out.stat().st_size, "prores",
                        "ProRes 4444 with 10-bit alpha; for editors")


def encode_mp4(
    frames_dir: Path, first_frame: int, fps: int, out: Path, width: int, height: int,
    *, background: str = "#FFFFFF", crf: int = 20, ffmpeg: str = "ffmpeg",
) -> EncodeResult:
    """Flatten alpha onto a solid background for maximum compatibility."""
    color = background.lstrip("#")
    if len(color) == 8:  # ignore alpha of the background colour
        color = color[:6]
    _run(
        [
            ffmpeg, "-y", "-loglevel", "error",
            *_image_input(frames_dir, first_frame, fps),
            "-filter_complex",
            f"[0:v]format=rgba[fg];color=c=0x{color}:s={width}x{height}[bg];"
            f"[bg][fg]overlay=format=auto,format=yuv420p[out]",
            "-map", "[out]",
            "-an",
            "-c:v", "libx264",
            "-crf", str(crf),
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            str(out),
        ]
    )
    return EncodeResult("mp4", str(out), out.stat().st_size, "h264",
                        f"opaque MP4 on {background}")


def write_timeline(frames: list[Path], fps: int, out_dir: Path, *, width: int, height: int,
                   loop: bool = True) -> dict:
    """Copy frames into ``out_dir`` and write a host-friendly timeline.json."""
    out_dir.mkdir(parents=True, exist_ok=True)
    names: list[str] = []
    for index, frame in enumerate(frames):
        target = out_dir / f"{index:04d}.png"
        if frame.resolve() != target.resolve():
            shutil.copy2(frame, target)
        names.append(target.name)
    timeline = {
        "schema": 1,
        "fps": fps,
        "frame_count": len(names),
        "duration": round(len(names) / fps, 6),
        "width": width,
        "height": height,
        "transparent": True,
        "loop": loop,
        "frames": names,
        "pattern": "%04d.png",
    }
    (out_dir / "timeline.json").write_text(
        json.dumps(timeline, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return timeline


def encode_all(
    frames_dir: Path,
    first_frame: int,
    fps: int,
    out_dir: Path,
    formats: Iterable[str],
    *,
    width: int,
    height: int,
    crf: int = 32,
    cpu_used: int = 4,
    mp4_background: str = "#FFFFFF",
    ffmpeg: str = "ffmpeg",
) -> list[EncodeResult]:
    out_dir.mkdir(parents=True, exist_ok=True)
    results: list[EncodeResult] = []
    for fmt in formats:
        if fmt == "webm":
            results.append(encode_webm(frames_dir, first_frame, fps, out_dir / "clip.webm",
                                       crf=crf, cpu_used=cpu_used, ffmpeg=ffmpeg))
        elif fmt == "apng":
            results.append(encode_apng(frames_dir, first_frame, fps, out_dir / "clip.apng",
                                       ffmpeg=ffmpeg))
        elif fmt == "webp":
            results.append(encode_webp(frames_dir, first_frame, fps, out_dir / "clip.webp",
                                       ffmpeg=ffmpeg))
        elif fmt == "mov":
            results.append(encode_mov(frames_dir, first_frame, fps, out_dir / "clip.mov",
                                      ffmpeg=ffmpeg))
        elif fmt == "mp4":
            results.append(
                encode_mp4(frames_dir, first_frame, fps, out_dir / "clip.mp4",
                           width, height, background=mp4_background, ffmpeg=ffmpeg)
            )
        elif fmt == "png":
            continue  # written by the renderer (frames/ + timeline.json)
        else:
            raise EncodeError(f"unknown format {fmt!r}; supported: {sorted(FORMATS)}")
    return results
