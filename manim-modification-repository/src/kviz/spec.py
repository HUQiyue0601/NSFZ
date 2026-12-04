"""Clip specification: validation, defaults and normalisation.

A clip spec is plain JSON so that an agent (or a human) can author it cheaply::

    {
      "canvas": {"width": 1080, "height": 720, "fps": 30},
      "theme": "paper",
      "objects": [{"id": "t", "type": "text", "text": "勾股定理"}],
      "steps": [{"op": "write", "target": "t"}, {"op": "wait", "seconds": 0.6}],
      "tail": 0.4
    }

``normalize_spec`` turns it into a deterministic *plan* consumed by
:mod:`kviz.scene_def`.  All validation errors are raised eagerly with a hint,
because an agent cannot debug a half-rendered video.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
from pathlib import Path
from typing import Any

from .expr import ExpressionError, compile_expression
from .theme import SIZE_TOKENS, Theme, resolve_color, resolve_theme

SCHEMA_VERSION = 1

#: Internal manim frame width for every clip.  ``canvas.width`` design pixels
#: always map onto this many manim units, which keeps layout resolution-free.
FRAME_WIDTH_UNITS = 10.8

DEFAULT_CANVAS = {"width": 1080, "height": 720, "fps": 30}
FPS_ALLOWED = (10, 12, 15, 20, 24, 25, 30, 50, 60)

OBJECT_TYPES = (
    "text",
    "math",
    "bullets",
    "rect",
    "circle",
    "ellipse",
    "polygon",
    "line",
    "arrow",
    "brace",
    "dot",
    "axes",
    "plot",
    "bar_chart",
    "image",
    "svg",
)

ANIMATION_OPS = (
    "write",
    "create",
    "fade_in",
    "fade_out",
    "move",
    "shift",
    "scale",
    "rotate",
    "color",
    "highlight",
    "indicate",
    "circumscribe",
    "morph",
    "wait",
    "group",
)

#: Ops that make an object visible (so it must not be pre-added).
_REVEAL_OPS = {"write", "create", "fade_in"}

#: Object types whose position comes from their own geometry (``points`` /
#: ``from``/``to``), not from ``at``.  For these, ``at`` is only an extra
#: design-pixel offset; an explicit ``at`` centers the bounding box on it.
INTRINSIC_TYPES = {"plot", "polygon", "line", "arrow", "brace"}

_ID_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")

_DEFAULT_RUN_TIME = {
    "write": 0.9,
    "create": 0.9,
    "fade_in": 0.6,
    "fade_out": 0.5,
    "move": 0.7,
    "shift": 0.7,
    "scale": 0.6,
    "rotate": 0.6,
    "color": 0.5,
    "highlight": 0.8,
    "indicate": 0.8,
    "circumscribe": 1.0,
    "morph": 1.0,
}


class SpecError(ValueError):
    """Raised for any invalid clip specification."""


# --------------------------------------------------------------------------
# small coercion helpers
# --------------------------------------------------------------------------


def _fail(message: str) -> None:
    raise SpecError(message)


def _as_dict(value: Any, where: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        _fail(f"{where} must be an object, got {type(value).__name__}")
    return value


def _num(value: Any, where: str, *, minimum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(f"{where} must be a number, got {value!r}")
    value = float(value)
    if not math.isfinite(value):
        _fail(f"{where} must be finite, got {value!r}")
    if minimum is not None and value < minimum:
        _fail(f"{where} must be >= {minimum}, got {value:g}")
    return value


def _int(value: Any, where: str, *, minimum: int | None = None) -> int:
    num = _num(value, where, minimum=minimum)
    return int(round(num))


def _point(value: Any, where: str) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        _fail(f"{where} must be [x, y], got {value!r}")
    return [_num(value[0], f"{where}[0]"), _num(value[1], f"{where}[1]")]


def _color(value: Any, theme: Theme, where: str, default: str) -> str:
    if value is None:
        value = default
    if not isinstance(value, str):
        _fail(f"{where} must be a colour string")
    try:
        return resolve_color(value, theme.colors)
    except ValueError as exc:
        _fail(f"{where}: {exc}")


def _font_size(value: Any, theme: Theme, where: str, default_token: str) -> float:
    if value is None:
        value = default_token
    if isinstance(value, str):
        if value not in SIZE_TOKENS:
            _fail(f"{where} must be a number of pixels or one of {SIZE_TOKENS}")
        return float(theme.sizes[value])
    return _num(value, where, minimum=1.0)


def _anchor(value: Any, where: str) -> str:
    if value is None:
        return "center"
    if value not in ("center", "left", "right"):
        _fail(f"{where} must be 'center', 'left' or 'right'")
    return value


def _base_object(obj: dict, theme: Theme, index: int) -> dict:
    if not isinstance(obj, dict):
        _fail(f"objects[{index}] must be an object")
    oid = obj.get("id")
    if not isinstance(oid, str) or not _ID_RE.match(oid):
        _fail(
            f"objects[{index}].id must match {_ID_RE.pattern} (letters, digits, '_', "
            "'-', '.'), e.g. 'title' or 'formula_1'"
        )
    otype = obj.get("type")
    if otype not in OBJECT_TYPES:
        _fail(f"objects[{index}] ({oid}): type must be one of {OBJECT_TYPES}")

    at = _point(obj.get("at", [0, 0]), f"objects[{index}].at")
    out = {
        "id": oid,
        "type": otype,
        "at": at,
        "z": _int(obj.get("z", 0), f"objects[{index}].z"),
        "rotation": _num(obj.get("rotation", 0), f"objects[{index}].rotation"),
        "scale": _num(obj.get("scale", 1), f"objects[{index}].scale", minimum=0.01),
        "opacity": _num(obj.get("opacity", 1), f"objects[{index}].opacity", minimum=0),
        "initial": bool(obj.get("initial", False)),
        "style": {},
    }
    if otype in INTRINSIC_TYPES:
        # A plot is laid out by its axes and a polygon/line/brace by its own
        # points; only an explicit ``at`` means "center the bounding box here".
        out["placed"] = bool(obj["placed"]) if "placed" in obj else "at" in obj
    return out


# --------------------------------------------------------------------------
# object normalisation
# --------------------------------------------------------------------------


def _norm_text(obj: dict, out: dict, theme: Theme, index: int) -> None:
    text = obj.get("text")
    if not isinstance(text, str) or not text.strip():
        _fail(f"objects[{index}].text must be a non-empty string")
    out["text"] = text
    out["font_px"] = _font_size(obj.get("font_px", obj.get("size")), theme,
                                f"objects[{index}].font_px", "body")
    out["style"]["color"] = _color(obj.get("color"), theme, f"objects[{index}].color", "text")
    out["font"] = str(obj.get("font") or theme.font)
    weight = obj.get("weight", "normal")
    if weight not in ("normal", "bold", "light"):
        _fail(f"objects[{index}].weight must be 'normal', 'bold' or 'light'")
    out["weight"] = weight
    out["align"] = _anchor(obj.get("align"), f"objects[{index}].align")
    out["line_spacing"] = _num(
        obj.get("line_spacing", 1.15), f"objects[{index}].line_spacing", minimum=0.5
    )
    max_width = obj.get("max_width")
    out["max_width"] = (
        None if max_width is None else _num(max_width, f"objects[{index}].max_width", minimum=1)
    )
    out["fit"] = bool(obj.get("fit", True))


def _norm_math(obj: dict, out: dict, theme: Theme, index: int) -> None:
    tex = obj.get("tex", obj.get("latex"))
    if isinstance(tex, str):
        parts = [tex]
    elif isinstance(tex, list) and tex and all(isinstance(t, str) for t in tex):
        parts = list(tex)
    else:
        _fail(f"objects[{index}].tex must be a string or a non-empty list of strings")
    out["tex"] = parts
    out["font_px"] = _font_size(obj.get("font_px", obj.get("size")), theme,
                                f"objects[{index}].font_px", "math")
    out["style"]["color"] = _color(obj.get("color"), theme, f"objects[{index}].color", "math")
    out["align"] = _anchor(obj.get("align"), f"objects[{index}].align")


def _norm_bullets(obj: dict, out: dict, theme: Theme, index: int) -> None:
    items = obj.get("items")
    if not isinstance(items, list) or not items or not all(isinstance(i, str) for i in items):
        _fail(f"objects[{index}].items must be a non-empty list of strings")
    out["items"] = items
    out["font_px"] = _font_size(obj.get("font_px", obj.get("size")), theme,
                                f"objects[{index}].font_px", "body")
    out["style"]["color"] = _color(obj.get("color"), theme, f"objects[{index}].color", "text")
    out["style"]["bullet_color"] = _color(
        obj.get("bullet_color"), theme, f"objects[{index}].bullet_color", "accent"
    )
    out["gap_px"] = _num(obj.get("gap_px", 18), f"objects[{index}].gap_px", minimum=0)
    out["font"] = str(obj.get("font") or theme.font)
    out["align"] = _anchor(obj.get("align"), f"objects[{index}].align")


def _norm_shape(obj: dict, out: dict, theme: Theme, index: int) -> None:
    kind = out["type"]
    if kind == "rect":
        out["w"] = _num(obj.get("w"), f"objects[{index}].w", minimum=1)
        out["h"] = _num(obj.get("h"), f"objects[{index}].h", minimum=1)
        out["radius"] = _num(obj.get("radius", 0), f"objects[{index}].radius", minimum=0)
    elif kind == "circle":
        out["r"] = _num(obj.get("r"), f"objects[{index}].r", minimum=1)
    elif kind == "ellipse":
        out["w"] = _num(obj.get("w"), f"objects[{index}].w", minimum=1)
        out["h"] = _num(obj.get("h"), f"objects[{index}].h", minimum=1)
    elif kind == "dot":
        out["r"] = _num(obj.get("r", 8), f"objects[{index}].r", minimum=0.5)
    elif kind == "polygon":
        pts = obj.get("points")
        if not isinstance(pts, list) or len(pts) < 3:
            _fail(f"objects[{index}].points must be a list of >= 3 [x, y] points")
        out["points"] = [_point(p, f"objects[{index}].points[{i}]") for i, p in enumerate(pts)]
    out["style"]["color"] = _color(
        obj.get("color"), theme, f"objects[{index}].color", "shape"
    )
    out["style"]["fill_color"] = _color(
        obj.get("fill_color"), theme, f"objects[{index}].fill_color", "shape"
    )
    out["fill_opacity"] = _num(
        obj.get("fill_opacity", 0), f"objects[{index}].fill_opacity", minimum=0
    )
    out["stroke_px"] = _num(
        obj.get("stroke_px", 4), f"objects[{index}].stroke_px", minimum=0
    )
    out["stroke_opacity"] = _num(
        obj.get("stroke_opacity", 1), f"objects[{index}].stroke_opacity", minimum=0
    )


def _norm_line(obj: dict, out: dict, theme: Theme, index: int) -> None:
    out["from"] = _point(obj.get("from"), f"objects[{index}].from")
    out["to"] = _point(obj.get("to"), f"objects[{index}].to")
    out["style"]["color"] = _color(obj.get("color"), theme, f"objects[{index}].color", "shape")
    out["stroke_px"] = _num(obj.get("stroke_px", 4), f"objects[{index}].stroke_px", minimum=0.5)
    out["dashed"] = bool(obj.get("dashed", False))
    if out["type"] == "arrow":
        out["tip_size"] = _num(obj.get("tip_size", 18), f"objects[{index}].tip_size", minimum=1)


def _norm_brace(obj: dict, out: dict, theme: Theme, index: int) -> None:
    out["from"] = _point(obj.get("from"), f"objects[{index}].from")
    out["to"] = _point(obj.get("to"), f"objects[{index}].to")
    out["direction"] = obj.get("direction", "up")
    if out["direction"] not in ("up", "down", "left", "right"):
        _fail(f"objects[{index}].direction must be 'up', 'down', 'left' or 'right'")
    out["style"]["color"] = _color(obj.get("color"), theme, f"objects[{index}].color", "muted")
    out["stroke_px"] = _num(obj.get("stroke_px", 4), f"objects[{index}].stroke_px", minimum=0.5)
    out["label"] = obj.get("label")
    if out["label"] is not None and not isinstance(out["label"], str):
        _fail(f"objects[{index}].label must be a string")


def _norm_axes(obj: dict, out: dict, theme: Theme, index: int) -> None:
    out["w"] = _num(obj.get("w", 720), f"objects[{index}].w", minimum=20)
    out["h"] = _num(obj.get("h", 420), f"objects[{index}].h", minimum=20)
    xr = obj.get("x_range", [-3, 3])
    yr = obj.get("y_range", [-2, 2])
    if not isinstance(xr, list) or len(xr) != 2:
        _fail(f"objects[{index}].x_range must be [min, max] with min < max")
    if not isinstance(yr, list) or len(yr) != 2:
        _fail(f"objects[{index}].y_range must be [min, max] with min < max")
    x_lo = _num(xr[0], f"objects[{index}].x_range[0]")
    x_hi = _num(xr[1], f"objects[{index}].x_range[1]")
    y_lo = _num(yr[0], f"objects[{index}].y_range[0]")
    y_hi = _num(yr[1], f"objects[{index}].y_range[1]")
    if not x_lo < x_hi:
        _fail(f"objects[{index}].x_range must be [min, max] with min < max")
    if not y_lo < y_hi:
        _fail(f"objects[{index}].y_range must be [min, max] with min < max")
    out["x_range"] = [x_lo, x_hi]
    out["y_range"] = [y_lo, y_hi]
    out["x_step"] = _num(obj.get("x_step", 1), f"objects[{index}].x_step", minimum=0.05)
    out["y_step"] = _num(obj.get("y_step", 1), f"objects[{index}].y_step", minimum=0.05)
    out["numbers"] = bool(obj.get("numbers", True))
    out["style"]["color"] = _color(obj.get("color"), theme, f"objects[{index}].color", "muted")
    out["style"]["label_color"] = _color(
        obj.get("label_color"), theme, f"objects[{index}].label_color", "muted"
    )
    out["font_px"] = _font_size(obj.get("font_px"), theme, f"objects[{index}].font_px", "small")
    for key in ("x_label", "y_label"):
        value = obj.get(key)
        if value is not None and not isinstance(value, str):
            _fail(f"objects[{index}].{key} must be a string")
        out[key] = value


def _norm_plot(obj: dict, out: dict, theme: Theme, index: int) -> None:
    axes_id = obj.get("axes")
    if not isinstance(axes_id, str) or not axes_id:
        _fail(f"objects[{index}].axes must be the id of an 'axes' object")
    out["axes"] = axes_id
    expr = obj.get("expr")
    points = obj.get("points")
    if expr is not None and points is not None:
        _fail(f"objects[{index}]: give either 'expr' or 'points', not both")
    if expr is not None:
        if not isinstance(expr, str) or not expr.strip():
            _fail(f"objects[{index}].expr must be a non-empty string")
        try:
            compile_expression(expr)
        except ExpressionError as exc:
            _fail(f"objects[{index}].expr: {exc}")
        out["expr"] = expr
        domain = obj.get("domain")
        if domain is not None:
            if (
                not isinstance(domain, list)
                or len(domain) != 2
                or not _num(domain[0], "domain[0]") < _num(domain[1], "domain[1]")
            ):
                _fail(f"objects[{index}].domain must be [start, end] with start < end")
            out["domain"] = [_num(domain[0], "domain[0]"), _num(domain[1], "domain[1]")]
        samples = _int(obj.get("samples", 200), f"objects[{index}].samples", minimum=8)
        if samples > 5000:
            _fail(f"objects[{index}].samples must be <= 5000, got {samples}")
        out["samples"] = samples
    elif points is not None:
        if not isinstance(points, list) or len(points) < 2:
            _fail(f"objects[{index}].points must be a list of >= 2 [x, y] points")
        out["points"] = [_point(p, f"objects[{index}].points[{i}]") for i, p in enumerate(points)]
    else:
        _fail(f"objects[{index}] needs 'expr' or 'points'")
    out["style"]["color"] = _color(obj.get("color"), theme, f"objects[{index}].color", "accent")
    out["stroke_px"] = _num(obj.get("stroke_px", 5), f"objects[{index}].stroke_px", minimum=0.5)


def _norm_bar_chart(obj: dict, out: dict, theme: Theme, index: int) -> None:
    values = obj.get("values")
    if not isinstance(values, list) or not values or not all(
        isinstance(v, (int, float)) and not isinstance(v, bool) for v in values
    ):
        _fail(f"objects[{index}].values must be a non-empty list of numbers")
    values = [_num(v, f"objects[{index}].values[{i}]") for i, v in enumerate(values)]
    if any(v < 0 for v in values):
        # The builder grows bars upward from y=0 and places the category labels
        # under the bars; negative values would push labels / axes off-layout.
        _fail(f"objects[{index}].values must be non-negative (bar charts grow from 0)")
    labels = obj.get("labels")
    if labels is None:
        labels = [str(i + 1) for i in range(len(values))]
    if not isinstance(labels, list) or len(labels) != len(values):
        _fail(f"objects[{index}].labels must be a list with the same length as values")
    out["values"] = values
    out["labels"] = [str(v) for v in labels]
    out["w"] = _num(obj.get("w", 640), f"objects[{index}].w", minimum=20)
    out["h"] = _num(obj.get("h", 360), f"objects[{index}].h", minimum=20)
    out["style"]["color"] = _color(obj.get("color"), theme, f"objects[{index}].color", "accent")
    out["style"]["label_color"] = _color(
        obj.get("label_color"), theme, f"objects[{index}].label_color", "text"
    )
    out["font_px"] = _font_size(obj.get("font_px"), theme, f"objects[{index}].font_px", "small")
    out["show_values"] = bool(obj.get("show_values", False))
    out["gap_px"] = _num(obj.get("gap_px", 12), f"objects[{index}].gap_px", minimum=0)
    out["opacity_value"] = _num(
        obj.get("bar_opacity", 0.85), f"objects[{index}].bar_opacity", minimum=0
    )


def _norm_asset(obj: dict, out: dict, theme: Theme, index: int, base_dir: Path) -> None:
    src = obj.get("src")
    if not isinstance(src, str) or not src:
        _fail(f"objects[{index}].src must be a file path")
    path = Path(src)
    if not path.is_absolute():
        path = (base_dir / path).resolve()
    if not path.exists():
        _fail(f"objects[{index}].src does not exist: {path}")
    if not path.is_file():
        _fail(f"objects[{index}].src is not a file: {path}")
    out["src"] = str(path)
    out["w"] = _num(obj["w"], f"objects[{index}].w", minimum=1) if "w" in obj else None
    out["h"] = _num(obj["h"], f"objects[{index}].h", minimum=1) if "h" in obj else None
    if out["w"] is None and out["h"] is None:
        out["scale_px"] = _num(obj.get("scale_px", 1), f"objects[{index}].scale_px", minimum=0.1)


def normalize_object(
    obj: dict, theme: Theme, index: int, base_dir: Path, *, forced_id: str | None = None
) -> dict:
    out = _base_object(obj, theme, index)
    if forced_id is not None:
        out["id"] = forced_id
    kind = out["type"]
    if kind == "text":
        _norm_text(obj, out, theme, index)
    elif kind == "math":
        _norm_math(obj, out, theme, index)
    elif kind == "bullets":
        _norm_bullets(obj, out, theme, index)
    elif kind in ("rect", "circle", "ellipse", "polygon", "dot"):
        _norm_shape(obj, out, theme, index)
    elif kind in ("line", "arrow"):
        _norm_line(obj, out, theme, index)
    elif kind == "brace":
        _norm_brace(obj, out, theme, index)
    elif kind == "axes":
        _norm_axes(obj, out, theme, index)
    elif kind == "plot":
        _norm_plot(obj, out, theme, index)
    elif kind == "bar_chart":
        _norm_bar_chart(obj, out, theme, index)
    elif kind in ("image", "svg"):
        _norm_asset(obj, out, theme, index, base_dir)
    return out


# --------------------------------------------------------------------------
# step normalisation
# --------------------------------------------------------------------------


def _walk_steps(steps: list[dict]):
    """Yield every normalised step, flattening ``group`` children in order."""
    for step in steps:
        yield step
        if step["op"] == "group":
            yield from _walk_steps(step["steps"])


def _norm_step(
    step: Any, theme: Theme, where: str, object_ids: set[str], base_dir: Path
) -> dict:
    if not isinstance(step, dict):
        _fail(f"{where} must be an object")
    op = step.get("op")
    if op not in ANIMATION_OPS:
        _fail(f"{where}.op must be one of {ANIMATION_OPS}")

    if op == "wait":
        seconds = _num(step.get("seconds", 0.5), f"{where}.seconds", minimum=0)
        return {"op": "wait", "seconds": seconds}

    if op == "group":
        steps = step.get("steps")
        if not isinstance(steps, list) or not steps:
            _fail(f"{where}.steps must be a non-empty list")
        children = [
            _norm_step(s, theme, f"{where}.steps[{i}]", object_ids, base_dir)
            for i, s in enumerate(steps)
        ]
        lag = _num(step.get("lag_ratio", 0.0), f"{where}.lag_ratio", minimum=0)
        return {"op": "group", "steps": children, "lag_ratio": lag,
                "run_time": None if step.get("run_time") is None
                else _num(step["run_time"], f"{where}.run_time", minimum=0.01)}

    target = step.get("target")
    if not isinstance(target, str) or target not in object_ids:
        _fail(
            f"{where}.target must be the id of an existing object; got {target!r}, "
            f"known ids: {sorted(object_ids)}"
        )

    run_time = step.get("run_time")
    if run_time is not None:
        run_time = _num(run_time, f"{where}.run_time", minimum=0.01)

    out: dict[str, Any] = {"op": op, "target": target, "run_time": run_time}

    if op == "move":
        out["to"] = _point(step.get("to"), f"{where}.to")
    elif op == "shift":
        out["by"] = _point(step.get("by", step.get("shift")), f"{where}.by")
    elif op == "scale":
        out["factor"] = _num(step.get("factor", 1.2), f"{where}.factor", minimum=0.01)
    elif op == "rotate":
        out["degrees"] = _num(step.get("degrees", 90), f"{where}.degrees")
    elif op in ("color", "highlight", "indicate", "circumscribe"):
        out["color"] = _color(step.get("color"), theme, f"{where}.color", "accent2")
        out["scale_factor"] = _num(
            step.get("scale_factor", 1.15), f"{where}.scale_factor", minimum=1.0
        )
        out["buff_px"] = _num(step.get("buff_px", 8), f"{where}.buff_px", minimum=0)
    elif op == "fade_in":
        out["shift_px"] = _point(step.get("shift", [0, 0]), f"{where}.shift")
    elif op == "morph":
        to = step.get("to")
        if not isinstance(to, dict):
            _fail(f"{where}.to must be an object description")
        if "id" in to and to["id"] != target:
            _fail(f"{where}.to must not change the id ({target!r})")
        merged = dict(to)
        merged.pop("id", None)
        merged.pop("placed", None)  # internal: derived from whether ``at`` is given
        merged["type"] = merged.get("type", "text")
        merged["id"] = target
        target_desc = normalize_object(merged, theme, 0, base_dir)
        # A morph target must not rely on inherited animation fields.
        out["to_object"] = target_desc
        out["has_at"] = "at" in to
    elif op in ("write", "create", "fade_out"):
        if step.get("stagger") is not None:
            out["stagger"] = _num(step["stagger"], f"{where}.stagger", minimum=0)
    else:  # pragma: no cover - guarded by ANIMATION_OPS
        _fail(f"{where}.op unsupported: {op}")
    return out


# --------------------------------------------------------------------------
# spec normalisation
# --------------------------------------------------------------------------


def normalize_canvas(value: Any) -> dict[str, int]:
    canvas = _as_dict(value, "canvas")
    width = _int(canvas.get("width", DEFAULT_CANVAS["width"]), "canvas.width", minimum=160)
    height = _int(canvas.get("height", DEFAULT_CANVAS["height"]), "canvas.height", minimum=90)
    fps = _int(canvas.get("fps", DEFAULT_CANVAS["fps"]), "canvas.fps", minimum=1)
    if width % 2 or height % 2:
        _fail("canvas.width and canvas.height must be even numbers (video framing)")
    if width > 3840 or height > 2160:
        _fail(
            f"canvas {width}x{height} exceeds the supported maximum 3840x2160"
        )
    if fps not in FPS_ALLOWED:
        _fail(f"canvas.fps must be one of {FPS_ALLOWED}, got {fps}")
    return {"width": width, "height": height, "fps": fps}


def normalize_spec(
    spec: dict,
    *,
    theme: Theme | None = None,
    canvas: dict | None = None,
    base_dir: str | os.PathLike | None = None,
) -> dict:
    """Validate *spec* and return the canonical plan dict."""
    spec = _as_dict(spec, "spec")
    version = spec.get("version", SCHEMA_VERSION)
    if version != SCHEMA_VERSION:
        _fail(f"unsupported spec version {version!r}; this build speaks v{SCHEMA_VERSION}")

    base = Path(base_dir) if base_dir else Path.cwd()
    if theme is None:
        try:
            clip_theme = resolve_theme(spec.get("theme"))
        except (TypeError, ValueError) as exc:
            _fail(f"theme: {exc}")
    else:
        clip_theme = theme

    canvas = normalize_canvas(spec.get("canvas") if canvas is None else canvas)

    if spec.get("clip_theme") is not None:
        try:
            clip_theme = resolve_theme(spec["clip_theme"])
        except (TypeError, ValueError) as exc:
            _fail(f"clip_theme: {exc}")

    background = spec.get("background", "transparent")
    if background != "transparent":
        if not isinstance(background, str):
            _fail("background must be 'transparent' or a colour string")
        try:
            background = resolve_color(background, clip_theme.colors)
        except ValueError as exc:
            _fail(f"background: {exc}")

    objects_raw = spec.get("objects", [])
    if not isinstance(objects_raw, list):
        _fail("objects must be a list")

    objects: list[dict] = []
    ids: set[str] = set()
    centre = [canvas["width"] / 2.0, canvas["height"] / 2.0]
    for i, obj in enumerate(objects_raw):
        if (
            isinstance(obj, dict)
            and "at" not in obj
            and obj.get("type") not in INTRINSIC_TYPES  # geometry defines its place
        ):
            obj = {**obj, "at": centre}
        norm = normalize_object(obj, clip_theme, i, base)
        if norm["id"] in ids:
            _fail(f"duplicate object id {norm['id']!r}")
        ids.add(norm["id"])
        objects.append(norm)

    steps_raw = spec.get("steps", [])
    if not isinstance(steps_raw, list):
        _fail("steps must be a list")
    steps = [
        _norm_step(s, clip_theme, f"steps[{i}]", ids, base)
        for i, s in enumerate(steps_raw)
    ]

    # Cross-object validation: plot -> axes, morph targets, colourable objects.
    by_id = {o["id"]: o for o in objects}
    for obj in objects:
        if obj["type"] == "plot":
            axes = by_id.get(obj["axes"])
            if axes is None or axes["type"] != "axes":
                _fail(
                    f"object {obj['id']!r}: axes reference {obj['axes']!r} must point to "
                    "an 'axes' object"
                )
    for step in _walk_steps(steps):
        if "target" not in step:  # wait / group wrappers carry no target
            continue
        src = by_id[step["target"]]
        if step["op"] == "color" and src["type"] in ("image", "svg"):
            _fail(
                f"color steps are not supported for {src['type']} objects "
                f"({src['id']!r}); use the asset's own colours"
            )
        if step["op"] == "morph":
            target_desc = step["to_object"]
            if target_desc["type"] == "plot":
                axes = by_id.get(target_desc["axes"])
                if axes is None or axes["type"] != "axes":
                    _fail(
                        f"morph target plot for {src['id']!r}: axes reference "
                        f"{target_desc['axes']!r} must point to an 'axes' object"
                    )
            if (
                src["type"] in INTRINSIC_TYPES
                and not src.get("placed", True)
                and not step.get("has_at")
            ):
                _fail(
                    f"morph from {src['type']} requires an explicit 'at' in 'to' "
                    f"({src['id']!r}); its position comes from its own geometry and "
                    "has no absolute anchor to keep"
                )

    tail = _num(spec.get("tail", 0.0), "tail", minimum=0)
    if tail > 30:
        _fail("tail must be <= 30 seconds")

    # Replay the state machine eagerly: a step that animates an object after it
    # faded out (or a plot that outlives its axes) would otherwise only fail
    # inside the manim subprocess, with a much less useful error.
    from .state import ChainError, apply_steps

    try:
        final_state = apply_steps({o["id"]: o for o in objects}, steps)
    except ChainError as exc:
        _fail(f"steps: {exc}")
    for obj in final_state.values():
        if obj["type"] == "plot":
            axes = final_state.get(obj["axes"])
            if axes is None or axes["type"] != "axes":
                _fail(
                    f"plot {obj['id']!r} would outlive its axes {obj['axes']!r}; "
                    "also fade out the plot or keep the axes visible"
                )

    return {
        "schema": SCHEMA_VERSION,
        "canvas": {
            **canvas,
            "frame_width": FRAME_WIDTH_UNITS,
            "frame_height": FRAME_WIDTH_UNITS * canvas["height"] / canvas["width"],
        },
        "background": background,
        "theme": clip_theme.to_dict(),
        "objects": objects,
        "steps": steps,
        "tail": tail,
        "meta": {
            "title": "" if spec.get("title") is None else str(spec.get("title")),
            "notes": "" if spec.get("notes") is None else str(spec.get("notes")),
        },
    }


# --------------------------------------------------------------------------
# hashing / IO
# --------------------------------------------------------------------------


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def spec_hash(plan_or_spec: dict) -> str:
    return hashlib.sha256(canonical_json(plan_or_spec).encode("utf-8")).hexdigest()[:16]


def load_spec_file(path: str | os.PathLike) -> dict:
    path = Path(path)
    try:
        # utf-8-sig transparently drops a BOM written by Windows editors.
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        _fail(f"spec file not found: {path}")
    except UnicodeDecodeError as exc:
        _fail(f"spec file is not UTF-8: {path} ({exc})")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        _fail(f"invalid JSON in {path}: line {exc.lineno}, column {exc.colno}: {exc.msg}")


def deep_copy(value: Any) -> Any:
    return copy.deepcopy(value)


def to_raw(obj: dict) -> dict:
    """Inverse of :func:`normalize_object`.

    Sessions persist their end state with this form so that the next clip can be
    re-normalised together with the agent's new objects (ids, z-order, theme
    tokens resolved to hex).  ``normalize_object(to_raw(o)) == o`` is covered by
    a unit test.
    """
    kind = obj["type"]
    raw: dict[str, Any] = {
        "id": obj["id"],
        "type": kind,
        "at": list(obj["at"]),
        "z": obj["z"],
        "rotation": obj["rotation"],
        "scale": obj["scale"],
        "opacity": obj["opacity"],
    }
    style = obj.get("style", {})
    if kind == "text":
        raw.update(
            text=obj["text"], font_px=obj["font_px"], color=style["color"],
            font=obj["font"], weight=obj["weight"], align=obj["align"],
            line_spacing=obj["line_spacing"], max_width=obj["max_width"],
            fit=obj["fit"],
        )
    elif kind == "math":
        raw.update(
            tex=obj["tex"][0] if len(obj["tex"]) == 1 else list(obj["tex"]),
            font_px=obj["font_px"], color=style["color"], align=obj["align"],
        )
    elif kind == "bullets":
        raw.update(
            items=list(obj["items"]), font_px=obj["font_px"], color=style["color"],
            bullet_color=style["bullet_color"], gap_px=obj["gap_px"], font=obj["font"],
            align=obj.get("align", "center"),
        )
    elif kind in ("rect", "circle", "ellipse", "dot"):
        for key in ("w", "h", "r"):
            if key in obj:
                raw[key] = obj[key]
        if kind == "rect":
            raw["radius"] = obj["radius"]
        raw.update(
            color=style["color"], fill_color=style["fill_color"],
            fill_opacity=obj["fill_opacity"], stroke_px=obj["stroke_px"],
            stroke_opacity=obj["stroke_opacity"],
        )
    elif kind == "polygon":
        raw.update(
            points=[list(p) for p in obj["points"]], color=style["color"],
            fill_color=style["fill_color"], fill_opacity=obj["fill_opacity"],
            stroke_px=obj["stroke_px"], stroke_opacity=obj["stroke_opacity"],
        )
    elif kind in ("line", "arrow"):
        raw.update(
            **{"from": list(obj["from"]), "to": list(obj["to"])},
            color=style["color"], stroke_px=obj["stroke_px"], dashed=obj["dashed"],
        )
        if kind == "arrow":
            raw["tip_size"] = obj["tip_size"]
    elif kind == "brace":
        raw.update(
            **{"from": list(obj["from"]), "to": list(obj["to"])},
            direction=obj["direction"], color=style["color"],
            stroke_px=obj["stroke_px"], label=obj["label"],
        )
    elif kind == "axes":
        raw.update(
            w=obj["w"], h=obj["h"], x_range=list(obj["x_range"]),
            y_range=list(obj["y_range"]), x_step=obj["x_step"], y_step=obj["y_step"],
            numbers=obj["numbers"], color=style["color"],
            label_color=style["label_color"], font_px=obj["font_px"],
        )
        for key in ("x_label", "y_label"):
            if obj.get(key) is not None:
                raw[key] = obj[key]
    elif kind == "plot":
        raw.update(axes=obj["axes"], color=style["color"], stroke_px=obj["stroke_px"])
        if "expr" in obj:
            raw["expr"] = obj["expr"]
            if "domain" in obj:
                raw["domain"] = list(obj["domain"])
            raw["samples"] = obj["samples"]
        else:
            raw["points"] = [list(p) for p in obj["points"]]
    elif kind == "bar_chart":
        raw.update(
            values=list(obj["values"]), labels=list(obj["labels"]),
            w=obj["w"], h=obj["h"], color=style["color"],
            label_color=style["label_color"], font_px=obj["font_px"],
            show_values=obj["show_values"], gap_px=obj["gap_px"],
            bar_opacity=obj["opacity_value"],
        )
    elif kind in ("image", "svg"):
        raw["src"] = obj["src"]
        for key in ("w", "h"):
            if obj.get(key):
                raw[key] = obj[key]
        if not obj.get("w") and not obj.get("h"):
            raw["scale_px"] = obj["scale_px"]
    if kind in INTRINSIC_TYPES and not obj.get("placed", True):
        # Preserve "position comes from the geometry, `at` is only an offset".
        raw["placed"] = False
    return raw
