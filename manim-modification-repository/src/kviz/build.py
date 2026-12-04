"""Compile a normalised plan into manim mobjects and animations.

The DSL is deliberately *declarative*: every object is described by its state at
the beginning of a clip, every step describes an animation and the state it
leaves behind.  That makes a clip replayable and lets a session continue from
the exact final frame without pickling a live :class:`manim.Scene`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
from manim import (
    DOWN,
    LEFT,
    RIGHT,
    UP,
    Animation,
    AnimationGroup,
    Arrow,
    Axes,
    BarChart,
    Brace,
    Circle,
    Circumscribe,
    Create,
    DashedLine,
    Dot,
    Ellipse,
    FadeIn,
    FadeOut,
    ImageMobject,
    Indicate,
    LaggedStart,
    Line,
    MathTex,
    Mobject,
    Polygon,
    Rectangle,
    ReplacementTransform,
    RoundedRectangle,
    SVGMobject,
    Text,
    VGroup,
    Write,
)

from .spec import INTRINSIC_TYPES
from .theme import Theme

#: manim's ``Text`` weight argument wants upper-case Pango names.
_WEIGHT = {"normal": "NORMAL", "bold": "BOLD", "light": "LIGHT"}

#: Text-like objects use ``Write``; vector shapes use ``Create``.
_TEXT_LIKE = {"text", "math", "bullets"}

#: Objects that must degrade to ``FadeIn`` (no vector outline to draw).
_FADE_ONLY = {"image", "svg", "bar_chart"}

_MARGIN_PX = 48.0

#: closing punctuation that must not start a wrapped line
_NO_LINE_START = set("，。、；：！？）】》」』”’%…")
#: opening punctuation that must not end a wrapped line
_NO_LINE_END = set("（【《「『“‘")

_CHAR_WIDTH = {"space": 0.30, "narrow": 0.34, "ascii": 0.56, "wide": 1.0}


def _char_width(ch: str) -> float:
    code = ord(ch)
    if ch == " ":
        return _CHAR_WIDTH["space"]
    if code < 128:
        if ch in "iljtfrI.,:;'!|":
            return _CHAR_WIDTH["narrow"]
        return _CHAR_WIDTH["ascii"]
    return _CHAR_WIDTH["wide"]


def estimate_text_width(text: str, font_px: float) -> float:
    """Cheap width estimate used only for line-breaking decisions."""
    return sum(_char_width(ch) for ch in text) * font_px


def wrap_cjk(text: str, font_px: float, max_px: float) -> str:
    """Greedy line wrapping that understands CJK characters and words."""
    if not max_px or max_px <= 0:
        return text
    out_lines: list[str] = []
    for paragraph in text.split("\n"):
        if not paragraph:
            out_lines.append("")
            continue
        units: list[str] = []
        word = ""
        for ch in paragraph:
            if ord(ch) < 128 and not ch.isspace():
                word += ch
            else:
                if word:
                    units.append(word)
                    word = ""
                units.append(ch)
        if word:
            units.append(word)

        line = ""
        for unit in units:
            candidate = line + unit
            if line and estimate_text_width(candidate, font_px) > max_px:
                if unit[0] in _NO_LINE_START:
                    line = candidate
                    continue
                while line and line[-1] in _NO_LINE_END:
                    unit = line[-1] + unit
                    line = line[:-1]
                out_lines.append(line.rstrip())
                line = unit.lstrip()
            else:
                line = candidate
        out_lines.append(line.rstrip())
    return "\n".join(out_lines)


def _anchor_edge(align: str):
    return {"center": None, "left": LEFT, "right": RIGHT}[align]


def _ticks(start: float, end: float, step: float) -> list[float]:
    """Tick values in ``[start, end]`` at multiples of ``step`` (floats included)."""
    import math

    first = math.ceil(start / step - 1e-9) * step
    values = []
    value = first
    while value <= end + 1e-9 and len(values) < 200:
        values.append(round(value, 9))
        value += step
    return values


def _fmt_tick(value: float) -> str:
    if abs(value - round(value)) < 1e-6:
        return str(int(round(value)))
    return f"{value:g}"


def _nice_step(maximum: float, target: int = 4) -> float:
    """A human-friendly tick step (1/2/2.5/5 × 10^k) for a 0..maximum axis."""
    import math

    rough = max(maximum / max(target, 1), 1e-9)
    magnitude = 10 ** math.floor(math.log10(rough))
    for factor in (1, 2, 2.5, 5, 10):
        if factor * magnitude >= rough:
            return factor * magnitude
    return 10 * magnitude


@dataclass
class BuildContext:
    """Everything needed to turn object specs into mobjects."""

    plan: dict
    theme: Theme
    registry: dict[str, Mobject] = field(default_factory=dict)
    object_specs: dict[str, dict] = field(default_factory=dict)
    _order: dict[str, int] = field(default_factory=dict)

    def _plan_index(self, object_id: str) -> int:
        """Z-order tie-break from the *declared* object order, not build order."""
        if not self._order:
            self._order = {
                obj["id"]: index for index, obj in enumerate(self.plan["objects"])
            }
        return self._order.get(object_id, len(self._order))

    @property
    def unit(self) -> float:
        return self.plan["canvas"]["frame_width"] / self.plan["canvas"]["width"]

    @property
    def canvas(self) -> dict:
        return self.plan["canvas"]

    def point(self, at: list[float] | tuple[float, float]) -> np.ndarray:
        u = self.unit
        return np.array(
            [
                (float(at[0]) - self.canvas["width"] / 2.0) * u,
                (self.canvas["height"] / 2.0 - float(at[1])) * u,
                0.0,
            ]
        )

    def vector(self, delta: list[float] | tuple[float, float]) -> np.ndarray:
        u = self.unit
        return np.array([float(delta[0]) * u, -float(delta[1]) * u, 0.0])

    # ------------------------------------------------------------------
    # object construction
    # ------------------------------------------------------------------

    def build(self, obj: dict) -> Mobject:
        kind = obj["type"]
        builder = getattr(self, f"_build_{kind}", None)
        if builder is None:  # pragma: no cover - guarded by spec validation
            raise ValueError(f"unsupported object type {kind!r}")
        mob = builder(obj)
        mob.set_z_index(obj.get("z", 0) * 100 + self._plan_index(obj["id"]))
        if obj.get("rotation"):
            mob.rotate(math.radians(obj["rotation"]))
        if obj.get("scale", 1) != 1:
            mob.scale(obj["scale"])
        if obj.get("opacity", 1) != 1:
            mob.set_opacity(obj["opacity"])
        if kind in INTRINSIC_TYPES and not obj.get("placed", True):
            # The object's own geometry lays it out; ``at`` is only an offset.
            shift = obj.get("at") or [0, 0]
            if shift[0] or shift[1]:
                mob.shift(self.vector(shift))
        else:
            self._place(mob, obj)
        self.registry[obj["id"]] = mob
        self.object_specs[obj["id"]] = obj
        return mob

    def build_plan(self, objects: list[dict] | None = None) -> None:
        """Build a whole object list, axes before the plots that reference them."""
        items = list(self.plan["objects"] if objects is None else objects)
        # ``sorted`` is stable, so everything else keeps the declared order
        # (which also decides z-order ties).
        for obj in sorted(items, key=lambda o: 0 if o["type"] == "axes" else 1):
            self.build(obj)

    def _place(self, mob: Mobject, obj: dict) -> None:
        anchor = self.point(obj["at"])
        align = obj.get("align", "center")
        edge = _anchor_edge(align)
        if edge is None:
            mob.move_to(anchor)
        else:
            mob.move_to(anchor, aligned_edge=edge)

    # -- individual builders -------------------------------------------------

    def _build_text(self, obj: dict) -> Mobject:
        font_px = float(obj["font_px"])
        max_width = obj.get("max_width")
        if max_width is None and obj.get("fit", True):
            max_width = self.canvas["width"] - 2 * _MARGIN_PX
        text = obj["text"]
        if max_width:
            text = wrap_cjk(text, font_px, float(max_width))
        mob = Text(
            text,
            font=obj["font"],
            font_size=font_px * 0.75,
            color=obj["style"]["color"],
            weight=_WEIGHT[obj.get("weight", "normal")],
            line_spacing=obj.get("line_spacing", 1.15),
            should_center=True,
        )
        if max_width and mob.width > float(max_width) and mob.width > 0:
            mob.scale(float(max_width) / mob.width)
        return mob

    def _build_math(self, obj: dict) -> Mobject:
        fs = float(obj["font_px"]) * 0.75
        color = obj["style"]["color"]
        parts = obj["tex"]
        if len(parts) == 1:
            mob: Mobject = MathTex(parts[0], font_size=fs, color=color)
        else:
            rows = [MathTex(p, font_size=fs, color=color) for p in parts]
            mob = VGroup(*rows).arrange(DOWN, aligned_edge=LEFT, buff=0.18)
        return mob

    def _build_bullets(self, obj: dict) -> Mobject:
        font_px = float(obj["font_px"])
        rows = []
        for item in obj["items"]:
            dot = Circle(
                radius=font_px * 0.10 * self.unit,
                stroke_width=0,
                fill_opacity=1.0,
                color=obj["style"]["bullet_color"],
            )
            label = Text(
                item,
                font=obj["font"],
                font_size=font_px * 0.75,
                color=obj["style"]["color"],
            )
            row = VGroup(dot, label).arrange(RIGHT, buff=font_px * 0.22 * self.unit)
            rows.append(row)
        group = VGroup(*rows).arrange(DOWN, aligned_edge=LEFT, buff=obj["gap_px"] * self.unit)
        max_width = self.canvas["width"] - 2 * _MARGIN_PX
        if group.width > max_width * self.unit and group.width > 0:
            group.scale(max_width * self.unit / group.width)
        return group

    def _build_rect(self, obj: dict) -> Mobject:
        u = self.unit
        if obj.get("radius"):
            mob = RoundedRectangle(
                width=obj["w"] * u,
                height=obj["h"] * u,
                corner_radius=obj["radius"] * u,
            )
        else:
            mob = Rectangle(width=obj["w"] * u, height=obj["h"] * u)
        return self._style_shape(mob, obj)

    def _style_shape(self, mob: Mobject, obj: dict) -> Mobject:
        mob.set_stroke(
            color=obj["style"]["color"],
            width=obj["stroke_px"],
            opacity=obj["stroke_opacity"],
        )
        if obj["fill_opacity"] > 0:
            mob.set_fill(obj["style"]["fill_color"], opacity=obj["fill_opacity"])
        else:
            mob.set_fill(opacity=0)
        return mob

    def _build_circle(self, obj: dict) -> Mobject:
        return self._style_shape(Circle(radius=obj["r"] * self.unit), obj)

    def _build_ellipse(self, obj: dict) -> Mobject:
        return self._style_shape(
            Ellipse(width=obj["w"] * self.unit, height=obj["h"] * self.unit), obj
        )

    def _build_dot(self, obj: dict) -> Mobject:
        return Dot(
            radius=obj["r"] * self.unit,
            color=obj["style"]["color"],
            fill_opacity=1.0,
        )

    def _build_polygon(self, obj: dict) -> Mobject:
        points = [self.point(p) for p in obj["points"]]
        mob = Polygon(*points)
        return self._style_shape(mob, obj)

    def _build_line(self, obj: dict) -> Mobject:
        start, end = self.point(obj["from"]), self.point(obj["to"])
        cls = DashedLine if obj.get("dashed") else Line
        return cls(
            start,
            end,
            color=obj["style"]["color"],
            stroke_width=obj["stroke_px"],
        )

    def _build_arrow(self, obj: dict) -> Mobject:
        start, end = self.point(obj["from"]), self.point(obj["to"])
        length = float(np.linalg.norm(end - start))
        tip = obj["tip_size"] * self.unit
        if length:
            tip = min(tip, length * 0.4)
        return Arrow(
            start,
            end,
            color=obj["style"]["color"],
            stroke_width=obj["stroke_px"],
            tip_length=tip,
            buff=0,
        )

    def _build_brace(self, obj: dict) -> Mobject:
        start, end = self.point(obj["from"]), self.point(obj["to"])
        direction = {"up": UP, "down": DOWN, "left": LEFT, "right": RIGHT}[
            obj["direction"]
        ]
        brace = Brace(Line(start, end), direction=direction)
        brace.set_stroke(color=obj["style"]["color"], width=obj["stroke_px"])
        if obj.get("label"):
            label = Text(
                obj["label"],
                font=self.theme.font,
                font_size=float(obj.get("font_px", 32)) * 0.75,
                color=obj["style"]["color"],
            )
            brace.add(label.next_to(brace, direction, buff=0.12))
        return brace

    def _build_axes(self, obj: dict) -> Mobject:
        u = self.unit
        x0, x1 = obj["x_range"]
        y0, y1 = obj["y_range"]
        chart = Axes(
            x_range=[x0, x1, obj["x_step"]],
            y_range=[y0, y1, obj["y_step"]],
            x_length=obj["w"] * u,
            y_length=obj["h"] * u,
            tips=False,
            axis_config={"color": obj["style"]["color"], "stroke_width": 3},
        )
        chart.set_stroke(color=obj["style"]["color"])
        if obj["numbers"]:
            # manim's ``add_coordinates`` typesets labels with LaTeX; build
            # Pango labels so axes work without a TeX installation and match
            # the rest of the clip's typography.
            labels = VGroup()
            fs = obj["font_px"] * 0.55 * 0.75
            label_color = obj["style"]["label_color"]
            for value in _ticks(x0, x1, obj["x_step"]):
                if abs(value) < 1e-9:
                    continue
                label = Text(_fmt_tick(value), font=self.theme.font, font_size=fs,
                             color=label_color)
                label.next_to(chart.c2p(value, 0), DOWN, buff=0.1)
                labels.add(label)
            for value in _ticks(y0, y1, obj["y_step"]):
                if abs(value) < 1e-9:
                    continue
                label = Text(_fmt_tick(value), font=self.theme.font, font_size=fs,
                             color=label_color)
                label.next_to(chart.c2p(0, value), LEFT, buff=0.1)
                labels.add(label)
            if x0 <= 0 <= x1 and y0 <= 0 <= y1:
                origin = Text("0", font=self.theme.font, font_size=fs, color=label_color)
                origin.next_to(chart.c2p(0, 0), DOWN + LEFT, buff=0.1)
                labels.add(origin)
            chart.add(labels)
        chart.move_to(self.point(obj["at"]))
        if obj.get("x_label"):
            chart.add(
                Text(
                    obj["x_label"],
                    font=self.theme.font,
                    font_size=20,
                    color=obj["style"]["label_color"],
                ).next_to(chart.x_axis, RIGHT, buff=0.12)
            )
        if obj.get("y_label"):
            chart.add(
                Text(
                    obj["y_label"],
                    font=self.theme.font,
                    font_size=20,
                    color=obj["style"]["label_color"],
                ).next_to(chart.y_axis, UP, buff=0.12)
            )
        return chart

    def _build_plot(self, obj: dict) -> Mobject:
        axes = self.registry.get(obj["axes"])
        if axes is None or not isinstance(axes, Axes):
            raise ValueError(
                f"plot {obj['id']!r} needs axes {obj['axes']!r} to be created first"
            )
        color = obj["style"]["color"]
        stroke = obj["stroke_px"]
        if "expr" in obj:
            from .expr import compile_expression

            axes_spec = self.object_specs.get(obj["axes"], {})
            func = compile_expression(obj["expr"])
            domain = obj.get("domain") or axes_spec.get("x_range", [-3, 3])
            samples = int(obj.get("samples") or 200)
            span = float(domain[1]) - float(domain[0])
            step = span / max(samples - 1, 1) if span > 0 else 0.01
            return axes.plot(
                func,
                x_range=[domain[0], domain[1], step],
                color=color,
                stroke_width=max(stroke, 2),
                use_smoothing=False,
            )
        xs = [p[0] for p in obj["points"]]
        ys = [p[1] for p in obj["points"]]
        graph = axes.plot_line_graph(xs, ys, add_vertex_dots=False, line_color=color)
        graph.set_stroke(width=stroke)
        return graph

    def _build_bar_chart(self, obj: dict) -> Mobject:
        u = self.unit
        maximum = max(obj["values"]) or 1.0
        step = _nice_step(maximum, target=4)
        top = math.ceil(maximum / step) * step
        chart = BarChart(
            obj["values"],
            bar_names=None,
            y_range=[0, top, step],
            x_length=obj["w"] * u,
            y_length=obj["h"] * u,
            bar_colors=[obj["style"]["color"]] * len(obj["values"]),
            bar_fill_opacity=obj["opacity_value"],
            bar_width=0.55,
            bar_stroke_width=0,
            y_axis_config={"include_numbers": False},
        )
        label_color = obj["style"]["label_color"]
        fs = obj["font_px"] * 0.55 * 0.75
        # Y ticks in Pango (manim's include_numbers uses LaTeX-like labels).
        y_labels = VGroup()
        for value in _ticks(0, top, step):
            if abs(value) < 1e-9:
                continue
            label = Text(_fmt_tick(value), font=self.theme.font, font_size=fs,
                         color=label_color)
            label.next_to(chart.c2p(0, value), LEFT, buff=0.12)
            y_labels.add(label)
        chart.add(y_labels)
        # manim renders ``bar_names`` with LaTeX, which cannot typeset CJK;
        # build Pango labels ourselves so Chinese category names work.
        names = VGroup()
        for bar, name in zip(chart.bars, obj["labels"]):
            label = Text(
                name, font=self.theme.font, font_size=obj["font_px"] * 0.5,
                color=label_color,
            )
            label.next_to(bar, DOWN, buff=0.18)
            names.add(label)
        chart.add(names)
        if obj.get("show_values"):
            values = VGroup()
            for bar, value in zip(chart.bars, obj["values"]):
                text = str(int(value)) if float(value).is_integer() else f"{value:g}"
                label = Text(
                    text, font=self.theme.font, font_size=obj["font_px"] * 0.4,
                    color=label_color,
                )
                label.next_to(bar, UP, buff=0.08)
                values.add(label)
            chart.add(values)
        chart.move_to(self.point(obj["at"]))
        return chart

    def _build_image(self, obj: dict) -> Mobject:
        mob = ImageMobject(obj["src"])
        self._size_asset(mob, obj)
        return mob

    def _build_svg(self, obj: dict) -> Mobject:
        mob = SVGMobject(obj["src"])
        self._size_asset(mob, obj)
        return mob

    def _size_asset(self, mob: Mobject, obj: dict) -> None:
        u = self.unit
        if obj.get("w"):
            mob.set_width(obj["w"] * u)
        elif obj.get("h"):
            mob.set_height(obj["h"] * u)
        else:
            mob.set_height(obj.get("scale_px", 160) * u)

    # ------------------------------------------------------------------
    # animation construction
    # ------------------------------------------------------------------

    def _mob(self, target_id: str) -> Mobject:
        mob = self.registry.get(target_id)
        if mob is None:
            raise ValueError(f"animation targets unknown/removed object {target_id!r}")
        return mob

    def _anchored(self, target: Mobject, spec: dict, anim):
        """End a scale/rotate on the same pose the state rebuild produces.

        ``target.animate.scale``/``.rotate`` transform about the mobject's
        centre, while the canonical rebuild places aligned objects by their
        left/right edge (and centre-aligned ones by their centre).  Appending
        ``move_to`` makes the animation land exactly on that rebuilt pose; for
        centre-aligned objects it is a no-op.
        """
        if spec["type"] in INTRINSIC_TYPES and not spec.get("placed", True):
            return anim  # geometry-relative objects scale/rotate about their centre
        align = spec.get("align", "center")
        if align == "left":
            anim = anim.move_to(target.get_left(), aligned_edge=LEFT)
        elif align == "right":
            anim = anim.move_to(target.get_right(), aligned_edge=RIGHT)
        else:
            anim = anim.move_to(target.get_center())
        return anim

    def animation(self, step: dict) -> tuple[Animation | None, float | None]:
        """Return ``(animation, wait_seconds)`` for a normalised step."""
        op = step["op"]
        if op == "wait":
            return None, step["seconds"]
        if op == "group":
            children = [self.animation(child) for child in step["steps"]]
            anims = [a for a, _ in children if a is not None]
            waits = sum(w for _, w in children if w)
            if not anims:
                return None, waits
            group = (
                LaggedStart(*anims, lag_ratio=step["lag_ratio"])
                if step.get("lag_ratio")
                else AnimationGroup(*anims)
            )
            if step.get("run_time"):
                group.run_time = step["run_time"]
            return group, (waits or None)

        target = self._mob(step["target"])
        run_time = step.get("run_time")

        if op in ("write", "create", "fade_in"):
            kind = self.object_specs[step["target"]]["type"]
            stagger = step.get("stagger")
            children = list(target.submobjects)
            if op == "write" and kind not in _FADE_ONLY:
                if stagger and children:
                    anim: Animation = LaggedStart(
                        *[Write(child) for child in children], lag_ratio=float(stagger)
                    )
                else:
                    anim = Write(target)
            elif op == "create" and kind not in _FADE_ONLY:
                anim = Create(target)
            else:
                shift = step.get("shift_px") or [0, 0]
                anim = FadeIn(target, shift=self.vector(shift))
            return self._with_run_time(anim, run_time), None

        if op == "fade_out":
            return self._with_run_time(FadeOut(target), run_time), None

        if op == "move":
            edge = _anchor_edge(self.object_specs[step["target"]].get("align", "center"))
            dest = self.point(step["to"])
            anim = (
                target.animate.move_to(dest)
                if edge is None
                else target.animate.move_to(dest, aligned_edge=edge)
            )
            return self._with_run_time(anim, run_time), None

        if op == "shift":
            return self._with_run_time(target.animate.shift(self.vector(step["by"])), run_time), None

        if op == "scale":
            anim = target.animate.scale(step["factor"])
            anim = self._anchored(target, self.object_specs[step["target"]], anim)
            return self._with_run_time(anim, run_time), None

        if op == "rotate":
            anim = target.animate.rotate(math.radians(step["degrees"]))
            anim = self._anchored(target, self.object_specs[step["target"]], anim)
            return self._with_run_time(anim, run_time), None

        if op == "color":
            kind = self.object_specs[step["target"]]["type"]
            if kind == "bar_chart":
                # Rebuild colours only the bars from ``style.color``; recolouring
                # the whole chart here would repaint (and then snap back) the
                # tick labels and category names.
                bars = getattr(target, "bars", None)
                if bars:
                    anim = AnimationGroup(
                        *[bar.animate.set_color(step["color"]) for bar in bars]
                    )
                    return self._with_run_time(anim, run_time), None
            return self._with_run_time(target.animate.set_color(step["color"]), run_time), None

        if op in ("highlight", "indicate"):
            anim = Indicate(target, color=step["color"], scale_factor=step["scale_factor"])
            return self._with_run_time(anim, run_time), None

        if op == "circumscribe":
            anim = Circumscribe(target, color=step["color"], buff=step["buff_px"] * self.unit)
            return self._with_run_time(anim, run_time), None

        if op == "morph":
            # Capture the source spec *before* building the target: build()
            # registers the target under the same id and would otherwise
            # overwrite object_specs[target].
            src_obj = self.object_specs[step["target"]]
            src_align = src_obj.get("align", "center")
            if src_align == "left":
                src_anchor = target.get_left()
            elif src_align == "right":
                src_anchor = target.get_right()
            else:
                src_anchor = target.get_center()
            to_obj = step["to_object"]
            target_mob = self.build(to_obj)
            if not step.get("has_at"):
                edge = _anchor_edge(to_obj.get("align", "center"))
                if edge is None:
                    target_mob.move_to(src_anchor)
                else:
                    target_mob.move_to(src_anchor, aligned_edge=edge)
            target_mob.set_z_index(
                to_obj.get("z", 0) * 100 + self._plan_index(step["target"])
            )
            anim = ReplacementTransform(target, target_mob)
            self.registry[step["target"]] = target_mob
            return self._with_run_time(anim, run_time), None

        raise ValueError(f"unsupported op {op!r}")  # pragma: no cover

    @staticmethod
    def _with_run_time(anim, run_time: float | None):
        if not run_time:
            return anim
        if hasattr(anim, "anim_args"):
            # ``target.animate...`` produces an _AnimationBuilder; a plain
            # attribute assignment is ignored by its build(), the duration has
            # to travel as an animation argument.
            anim.anim_args["run_time"] = float(run_time)
            return anim
        anim.run_time = float(run_time)
        return anim


def first_ops(plan: dict) -> dict[str, str]:
    """Map object id -> the first op that references it (flattened)."""
    result: dict[str, str] = {}

    def visit(steps: list[dict]) -> None:
        for step in steps:
            if step["op"] == "group":
                visit(step["steps"])
            elif step["op"] != "wait":
                result.setdefault(step["target"], step["op"])

    visit(plan["steps"])
    return result


def build_context(plan: dict) -> BuildContext:
    theme = Theme(
        name=plan["theme"]["name"],
        font=plan["theme"]["font"],
        colors=plan["theme"]["colors"],
        sizes=plan["theme"]["sizes"],
    )
    return BuildContext(plan=plan, theme=theme)
