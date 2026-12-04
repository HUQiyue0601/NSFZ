"""Environment introspection: what this host can actually render.

Agents call this before authoring clips so they do not guess about ffmpeg,
LaTeX or Chinese fonts.
"""

from __future__ import annotations

import functools
import json
import os
import subprocess
from pathlib import Path

from . import __version__, encode, render
from .session import default_root
from .theme import pick_font, theme_names
from .spec import ANIMATION_OPS, OBJECT_TYPES


def _pkg_version(name: str) -> str | None:
    try:
        from importlib.metadata import version

        return version(name)
    except Exception:  # pragma: no cover
        return None


@functools.lru_cache(maxsize=1)
def _ffmpeg_encoders(ffmpeg: str) -> tuple[str, ...]:
    try:
        out = subprocess.run(
            [ffmpeg, "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=20,
        ).stdout
    except Exception:  # pragma: no cover
        return ()
    names = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and not line.startswith("Encoders"):
            names.append(parts[1].lstrip("."))
    return tuple(names)


@functools.lru_cache(maxsize=1)
def _latex_version(tex_bin: Path) -> str | None:
    latex = tex_bin / ("latex.exe" if os.name == "nt" else "latex")
    try:
        out = subprocess.run(
            [str(latex), "--version"], capture_output=True, text=True, timeout=20
        ).stdout
        return out.splitlines()[0].strip() if out else None
    except Exception:  # pragma: no cover
        return None


def capabilities() -> dict:
    """Return a JSON-serialisable description of the rendering environment."""
    ffmpeg = encode.find_ffmpeg()
    encoders = _ffmpeg_encoders(ffmpeg) if ffmpeg else ()
    tex = render.tex_bin()
    font = pick_font()
    from .theme import installed_fonts

    fonts = list(installed_fonts())
    cjk = [
        f for f in fonts
        if any(k in f.lower() for k in ("yahei", "song", "hei", "kai", "cjk", "noto sans sc", "pingfang", "han sans"))
    ]
    formats = {}
    for name, note in encode.FORMATS.items():
        if name == "png":
            available = True
            requires = None
        elif name == "webm":
            available = bool(ffmpeg) and "libvpx-vp9" in encoders
            requires = "libvpx-vp9"
        elif name == "apng":
            available = bool(ffmpeg) and "apng" in encoders
            requires = "apng"
        elif name == "webp":
            available = bool(ffmpeg) and "libwebp_anim" in encoders
            requires = "libwebp_anim"
        elif name == "mov":
            available = bool(ffmpeg) and "prores_ks" in encoders
            requires = "prores_ks"
        else:
            available = bool(ffmpeg) and "libx264" in encoders
            requires = "libx264"
        formats[name] = {"available": available, "requires": requires, "note": note}

    return {
        "kviz": __version__,
        "python": f"{os.sys.version_info.major}.{os.sys.version_info.minor}.{os.sys.version_info.micro}",
        "manim": _pkg_version("manim"),
        "ffmpeg": {
            "path": ffmpeg,
            "available": bool(ffmpeg),
            "version": render._ffmpeg_version(ffmpeg) if ffmpeg else None,
        },
        "latex": {
            "available": tex is not None,
            "bin": str(tex) if tex else None,
            "version": _latex_version(tex) if tex else None,
            "install_hint": "kviz setup-tex   # installs TinyTeX inside .venv/tinytex",
        },
        "fonts": {
            "default": font,
            "count": len(fonts),
            "cjk_candidates": cjk[:12],
            "set_inline": "objects[].font (family name) or theme.font",
        },
        "formats": formats,
        "themes": theme_names(),
        "object_types": list(OBJECT_TYPES),
        "operations": list(ANIMATION_OPS),
        "canvas_defaults": {"width": 1080, "height": 720, "fps": 30},
        "limits": {
            "clip_seconds_recommended": [1, 12],
            "canvas_max": [3840, 2160],
        },
        "sessions_root": str(default_root() / "sessions"),
        "env": {
            "KVIZ_HOME": os.environ.get("KVIZ_HOME"),
            "KVIZ_TEX_BIN": os.environ.get("KVIZ_TEX_BIN"),
        },
    }


def format_capabilities(data: dict) -> str:
    lines = [
        f"kviz {data['kviz']}  ·  python {data['python']}  ·  manim {data['manim']}",
        f"ffmpeg: {data['ffmpeg']['version'] or 'MISSING'}",
        f"latex : {data['latex']['version'] or 'MISSING (Text-only mode: no MathTex)'}",
        f"fonts : default={data['fonts']['default']!r}, {data['fonts']['count']} installed",
        "",
        "formats:",
    ]
    for name, info in data["formats"].items():
        mark = "OK " if info["available"] else "-- "
        lines.append(f"  {mark}{name:5s} {info['note']}")
    lines.append("")
    lines.append(f"sessions root: {data['sessions_root']}")
    return "\n".join(lines)


def capabilities_json() -> str:
    return json.dumps(capabilities(), ensure_ascii=False, indent=2)
