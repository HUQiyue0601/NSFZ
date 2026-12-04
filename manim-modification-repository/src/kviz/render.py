"""Rendering pipeline: plan -> manim PNG frames -> transparent video formats.

Design notes
------------
* One render per clip, rendered as a lossless RGBA PNG sequence.  All delivery
  formats are encoded from those frames, so adding a format never re-renders.
* The subprocess boundary isolates manim's global config and lets several clips
  render in parallel without fighting over Cairo state.
* The resulting clip directory is self-describing (``clip.json`` + ``plan.json``
  + frames), which is what the session store and MCP layer expose to agents.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import numpy as np
from PIL import Image

from . import encode
from .spec import FRAME_WIDTH_UNITS, spec_hash

MANIM_SCENE_NAME = "KvizScene"

QUALITY_PRESETS: dict[str, dict] = {
    "low": {"scale": 0.5, "fps_cap": 15, "crf": 40, "cpu_used": 5},
    "medium": {"scale": 1.0, "fps_cap": None, "crf": 34, "cpu_used": 4},
    "high": {"scale": 1.5, "fps_cap": None, "crf": 26, "cpu_used": 2},
}


class RenderError(RuntimeError):
    """Rendering failed; ``log`` points at the captured manim output."""

    def __init__(self, message: str, log: Path | None = None):
        super().__init__(message)
        self.log = log


@dataclass
class RenderOptions:
    quality: str = "medium"
    formats: tuple[str, ...] = ("webm",)
    keep_frames: bool = False
    keep_media: bool = False
    timeout: int = 900
    ffmpeg: str | None = None
    mp4_background: str = "#FFFFFF"
    fps: int | None = None
    pixel_width: int | None = None
    pixel_height: int | None = None

    def pixel_size(self, canvas: dict) -> tuple[int, int]:
        if self.pixel_width and self.pixel_height:
            return _even(self.pixel_width), _even(self.pixel_height)
        if self.quality not in QUALITY_PRESETS:
            raise RenderError(
                f"unknown quality {self.quality!r}; expected {sorted(QUALITY_PRESETS)}"
            )
        scale = QUALITY_PRESETS[self.quality]["scale"]
        return _even(canvas["width"] * scale), _even(canvas["height"] * scale)

    def effective_fps(self, canvas: dict) -> int:
        if self.fps:
            return int(self.fps)
        cap = QUALITY_PRESETS.get(self.quality, {}).get("fps_cap")
        return min(canvas["fps"], cap) if cap else canvas["fps"]

    def crf(self) -> int:
        return QUALITY_PRESETS.get(self.quality, {}).get("crf", 34)

    def cpu_used(self) -> int:
        return QUALITY_PRESETS.get(self.quality, {}).get("cpu_used", 4)


def _even(value: float | int) -> int:
    # Only enforce an even (2px) minimum: clamping one axis to a fixed 160px
    # would change the aspect ratio for small canvases at low quality.
    integer = max(2, int(round(float(value) / 2.0)) * 2)
    return integer


# --------------------------------------------------------------------------
# environment discovery
# --------------------------------------------------------------------------


def tex_bin() -> Path | None:
    """Locate a TeX distribution, preferring one installed inside the venv."""
    candidates = [
        os.environ.get("KVIZ_TEX_BIN"),
        str(Path(sys.executable).parent.parent / "tinytex" / "TinyTeX" / "bin" / "windows"),
        str(Path.home() / ".TinyTeX" / "bin" / "windows"),
    ]
    for candidate in candidates:
        if candidate and (Path(candidate) / "latex.exe").exists():
            return Path(candidate)
        if candidate and (Path(candidate) / "latex").exists():
            return Path(candidate)
    which = shutil.which("latex")
    return Path(which).parent if which else None


def latex_available() -> bool:
    return tex_bin() is not None


def ffmpeg_available() -> bool:
    return encode.find_ffmpeg() is not None


def manim_version() -> str:
    try:
        from importlib.metadata import version

        return version("manim")
    except Exception:  # pragma: no cover
        return "unknown"


def _ffmpeg_version(ffmpeg: str) -> str:
    try:
        out = subprocess.run([ffmpeg, "-version"], capture_output=True, text=True).stdout
        return out.splitlines()[0] if out else "unknown"
    except Exception:  # pragma: no cover
        return "unknown"


def subprocess_env(extra: dict | None = None) -> dict:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env.setdefault("PYTHONUTF8", "1")
    package_src = Path(__file__).resolve().parents[1]
    env["PYTHONPATH"] = str(package_src) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    tex = tex_bin()
    if tex:
        env["PATH"] = str(tex) + os.pathsep + env.get("PATH", "")
    if extra:
        env.update({str(k): str(v) for k, v in extra.items()})
    return env


# --------------------------------------------------------------------------
# frame discovery / analysis
# --------------------------------------------------------------------------


def _frame_files(media_dir: Path) -> list[Path]:
    files = list(media_dir.glob("images/**/*.png"))
    if not files:
        files = list(media_dir.glob("videos/**/*.png"))
    if not files:
        return []
    return sorted(files, key=lambda p: int(p.stem) if p.stem.isdigit() else 0)


def _read_rgba(path: Path) -> np.ndarray:
    with Image.open(path) as image:
        return np.asarray(image.convert("RGBA"))


def _frame_stats(paths: list[Path]) -> dict:
    """Alpha presence, content bounding box and best-looking poster frame."""
    sample = paths
    if len(paths) > 12:
        step = max(1, len(paths) // 10)
        sample = paths[::step] + [paths[-1]]
    # The poster should show the settled content near the end, not an early
    # oversized shape that is about to fade out nor a half-drawn Write frame.
    tail = paths[max(0, int(len(paths) * 0.6)):] or paths[-1:]
    poster_sample = tail[:: max(1, len(tail) // 8)] + [tail[-1]]
    x0 = y0 = 10**9
    x1 = y1 = -1
    min_alpha = 255
    transparent_ratio = 0.0
    for path in sample:
        arr = _read_rgba(path)
        alpha = arr[..., 3]
        min_alpha = min(min_alpha, int(alpha.min()))
        if alpha.size:
            transparent_ratio = max(
                transparent_ratio, float((alpha < 250).mean())
            )
        ys, xs = np.nonzero(alpha > 0)
        if xs.size:
            x0 = min(x0, int(xs.min()))
            y0 = min(y0, int(ys.min()))
            x1 = max(x1, int(xs.max()))
            y1 = max(y1, int(ys.max()))
    counts = [int((_read_rgba(path)[..., 3] > 0).sum()) for path in poster_sample]
    threshold = max(counts) * 0.6 if counts else 0
    best_path = poster_sample[-1]
    for path, count in zip(poster_sample, counts):
        if count >= threshold:
            best_path = path
    canvas_h, canvas_w = _read_rgba(paths[0]).shape[:2]
    if x1 < 0:
        bbox = [0, 0, canvas_w, canvas_h]
    else:
        bbox = [x0, y0, x1 - x0 + 1, y1 - y0 + 1]
    corner = _read_rgba(paths[0])[0, 0, 3]
    return {
        "has_alpha": min_alpha < 255,
        "min_alpha": min_alpha,
        "background_alpha": int(corner),
        "transparent_ratio": round(transparent_ratio, 4),
        "bbox": bbox,
        "width": canvas_w,
        "height": canvas_h,
        "poster_frame": best_path,
    }


def frame_sha256(path: Path) -> str:
    import hashlib

    return hashlib.sha256(_read_rgba(path).tobytes()).hexdigest()


# --------------------------------------------------------------------------
# main entry point
# --------------------------------------------------------------------------


def render_plan(
    plan: dict,
    out_dir: str | os.PathLike,
    options: RenderOptions | None = None,
) -> dict:
    options = options or RenderOptions()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    canvas = plan["canvas"]
    width, height = options.pixel_size(canvas)
    fps = options.effective_fps(canvas)
    ffmpeg = encode.find_ffmpeg(options.ffmpeg)
    wanted = _clean_formats(options.formats, have_ffmpeg=ffmpeg is not None)

    plan_path = out_dir / "plan.json"
    plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
    scene_file = out_dir / "scene.py"
    scene_file.write_text(
        "# generated by kviz - do not edit\n"
        "from kviz.scene_def import KvizScene as _KvizSceneBase\n\n\n"
        "class KvizScene(_KvizSceneBase):\n"
        "    pass\n",
        encoding="utf-8",
    )
    media_dir = out_dir / "media"
    if media_dir.exists():
        shutil.rmtree(media_dir)
    frames_out = out_dir / "frames"
    if frames_out.exists():
        shutil.rmtree(frames_out)
    shutil.rmtree(out_dir / "__pycache__", ignore_errors=True)

    cmd = [
        sys.executable, "-m", "manim", "render",
        str(scene_file), MANIM_SCENE_NAME,
        "--format=png-sequence",
        "-t",
        "--media_dir", str(media_dir),
        "-o", "clip",
    ]
    env = subprocess_env(
        {
            "KVIZ_PLAN": plan_path,
            "KVIZ_PIXEL_WIDTH": width,
            "KVIZ_PIXEL_HEIGHT": height,
            "KVIZ_FPS": fps,
        }
    )
    started = time.time()
    log_path = out_dir / "render.log"
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, timeout=options.timeout,
        )
        stdout, stderr, code = proc.stdout or "", proc.stderr or "", proc.returncode
    except subprocess.TimeoutExpired as exc:
        log_path.write_text(f"TIMEOUT after {options.timeout}s\n{exc}", encoding="utf-8")
        raise RenderError(
            f"manim timed out after {options.timeout}s; see {log_path}", log_path
        ) from exc
    elapsed = time.time() - started
    log_path.write_text(
        "CMD: " + " ".join(cmd) + "\n\nSTDOUT:\n" + stdout + "\n\nSTDERR:\n" + stderr,
        encoding="utf-8",
    )

    frames = _frame_files(media_dir)
    if code != 0 or not frames:
        tail = "\n".join((stderr or stdout).splitlines()[-30:])
        raise RenderError(
            f"manim render failed (exit {code}) for {out_dir.name}; see {log_path}\n{tail}",
            log_path,
        )

    first_frame_id = int(frames[0].stem) if frames[0].stem.isdigit() else 0
    for index, frame in enumerate(frames):
        expected = f"{index:04d}"
        if frame.stem != expected and first_frame_id == 0:
            raise RenderError(f"non-contiguous frame numbering at {frame.name}")

    first_png = out_dir / "first.png"
    last_png = out_dir / "last.png"
    shutil.copy2(frames[0], first_png)
    shutil.copy2(frames[-1], last_png)

    stats = _frame_stats(frames)
    poster_png = out_dir / "poster.png"
    shutil.copy2(stats["poster_frame"], poster_png)
    results: list[dict] = []
    if wanted:
        results = [
            r.to_dict()
            for r in encode.encode_all(
                frames[0].parent, first_frame_id, fps, out_dir, wanted,
                width=width, height=height, crf=options.crf(),
                cpu_used=options.cpu_used(),
                mp4_background=options.mp4_background,
                ffmpeg=ffmpeg or "ffmpeg",
            )
        ]

    timeline = None
    if "png" in wanted or options.keep_frames:
        timeline = encode.write_timeline(
            frames, fps, out_dir / "frames", width=width, height=height
        )

    manifest = {
        "schema": 1,
        "spec_hash": spec_hash(plan),
        "canvas": {
            "width": canvas["width"],
            "height": canvas["height"],
            "fps": canvas["fps"],
            "frame_width": FRAME_WIDTH_UNITS,
            "frame_height": canvas["frame_height"],
            "background": plan["background"],
        },
        "pixel": {"width": stats["width"], "height": stats["height"]},
        "fps": fps,
        "frame_count": len(frames),
        "duration": round(len(frames) / fps, 4),
        "transparent": bool(stats["background_alpha"] == 0 and stats["has_alpha"]),
        "alpha": {
            "has_alpha": stats["has_alpha"],
            "min_alpha": stats["min_alpha"],
            "background_alpha": stats["background_alpha"],
            "transparent_ratio": stats["transparent_ratio"],
        },
        "bbox": stats["bbox"],
        "first_frame": str(first_png),
        "last_frame": str(last_png),
        "poster": str(poster_png),
        "first_frame_sha256": frame_sha256(first_png),
        "last_frame_sha256": frame_sha256(last_png),
        "formats": {r["format"]: r for r in results},
        "png_sequence": timeline,
        "title": plan.get("meta", {}).get("title", ""),
        "steps": len(plan["steps"]),
        "objects": len(plan["objects"]),
        "quality": options.quality,        "render": {
            "elapsed_s": round(elapsed, 2),
            "manim": manim_version(),
            "ffmpeg": _ffmpeg_version(ffmpeg) if ffmpeg else None,
            "log": str(log_path),
        },
        "paths": {
            "dir": str(out_dir),
            "plan": str(plan_path),
            "poster": str(poster_png),
        },
    }
    if "webm" in manifest["formats"]:
        manifest["embed"] = {
            "video": (
                f'<video src="clip.webm" autoplay muted loop playsinline '
                f'width="{stats["width"]}"></video>'
            )
        }
    if timeline is not None:
        frames_bytes = sum(f.stat().st_size for f in (out_dir / "frames").glob("*.png"))
        manifest["formats"]["png"] = {
            "format": "png",
            "path": str(out_dir / "frames"),
            "bytes": frames_bytes,
            "codec": "png",
            "note": "PNG frame sequence + timeline.json for host-driven playback",
        }
    (out_dir / "clip.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if not options.keep_media:
        shutil.rmtree(media_dir, ignore_errors=True)
    return manifest


def _clean_formats(formats: Iterable[str], *, have_ffmpeg: bool) -> list[str]:
    cleaned: list[str] = []
    for fmt in formats:
        if fmt in cleaned:
            continue
        if fmt not in encode.FORMATS:
            raise RenderError(f"unknown format {fmt!r}; supported: {sorted(encode.FORMATS)}")
        if fmt == "png" or have_ffmpeg:
            cleaned.append(fmt)
        else:
            raise RenderError("ffmpeg is required for video/animated formats")
    return cleaned
