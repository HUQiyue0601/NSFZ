"""The generic manim scene that executes a kviz plan.

All clip geometry lives in a JSON plan; this module only turns it into manim
mobjects/animations.  Resolution, fps and aspect ratio are applied at *import*
time because manim snapshots those values when it builds the Scene camera.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from manim import Scene, config

from .build import build_context, first_ops
from .state import apply_steps

_PLAN_ENV = "KVIZ_PLAN"


def _patch_repeat_frames() -> None:
    """Make ``--format=png-sequence`` honour static waits.

    manim's Cairo renderer emits ``write_frame(pixels, repeat=N)`` for a static
    ``wait``; the image-sequence branch only writes a single PNG, silently
    dropping ``N-1`` frames (and therefore the hold).  kviz relies on frame
    counts for timing, so write the repeated frames explicitly.
    """
    from manim.scene.scene_file_writer import SceneFileWriter

    if getattr(SceneFileWriter, "_kviz_repeat_patch", False):
        return
    original = SceneFileWriter.write_frame

    def write_frame(self, pixels, *, repeat: int = 1):
        if repeat > 1 and self.output_spec.is_image_sequence:
            from PIL import Image

            image = Image.fromarray(pixels)
            for _ in range(repeat):
                self.output_image(image)
            return
        return original(self, pixels, repeat=repeat)

    SceneFileWriter.write_frame = write_frame  # type: ignore[method-assign]
    SceneFileWriter._kviz_repeat_patch = True  # type: ignore[attr-defined]


_patch_repeat_frames()


def load_plan() -> dict:
    path = os.environ.get(_PLAN_ENV)
    if not path:
        raise RuntimeError(f"{_PLAN_ENV} is not set; kviz scenes must be rendered via kviz")
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _configure_from_plan() -> dict | None:
    path = os.environ.get(_PLAN_ENV)
    if not path:
        return None
    plan = json.loads(Path(path).read_text(encoding="utf-8"))
    canvas = plan["canvas"]
    config.frame_width = canvas["frame_width"]
    config.frame_height = canvas["frame_height"]
    config.pixel_width = int(os.environ.get("KVIZ_PIXEL_WIDTH", canvas["width"]))
    config.pixel_height = int(os.environ.get("KVIZ_PIXEL_HEIGHT", canvas["height"]))
    config.frame_rate = int(os.environ.get("KVIZ_FPS", canvas["fps"]))
    config.background_opacity = 0.0
    config.transparent = True
    return plan


# manim imports this module before instantiating the Scene; apply config now.
_IMPORT_PLAN = _configure_from_plan()


class KvizScene(Scene):
    """Executes the plan referenced by ``KVIZ_PLAN``."""

    def setup(self) -> None:
        self.plan = _IMPORT_PLAN or load_plan()
        if self.plan["background"] == "transparent":
            self.camera.background_opacity = 0
        else:
            self.camera.background_color = self.plan["background"]
            self.camera.background_opacity = 1

    def construct(self) -> None:
        plan = self.plan
        ctx = build_context(plan)
        ops = first_ops(plan)

        # Build everything first so that plots can reference their axes.
        ctx.build_plan()

        reveals = {"write", "create", "fade_in"}
        pre = [
            obj["id"]
            for obj in plan["objects"]
            if obj.get("initial") or ops.get(obj["id"]) not in reveals
        ]
        if pre:
            # z-index was assigned at build time; add in that order.
            self.add(*[ctx.registry[oid] for oid in sorted(pre, key=lambda i: ctx.registry[i].z_index)])

        # Emit one pristine hand-off frame before the first animation.  Without
        # it, frame 0 is the first animation at alpha≈0 (e.g. a morph already
        # carrying the target's style), which would break seam equality.
        self.renderer.update_frame(self)
        self.wait(1.0 / config.frame_rate)

        for step in plan["steps"]:
            anim, wait = ctx.animation(step)
            if anim is not None:
                self.play(anim)
            if wait:
                self.wait(wait)

        # Normalise the end state: rebuild every surviving object from the
        # state machine and swap it in.  Animations (Write/Transform/...) can
        # leave sub-pixel differences versus a freshly built mobject, which
        # would make the next clip's first frame differ from this clip's last
        # frame by a few anti-aliased pixels.  Rebuilding guarantees the seam.
        final_objects = apply_steps(
            {obj["id"]: obj for obj in plan["objects"]}, plan["steps"]
        )
        self.clear()
        if final_objects:
            final_ctx = build_context(plan)
            final_ctx.build_plan(list(final_objects.values()))
            self.add(
                *sorted(final_ctx.registry.values(), key=lambda mob: mob.z_index)
            )
        # Always render at least one frame of the normalised end state.  A static
        # `wait` reuses the camera buffer, so refresh it after the swap.
        self.renderer.update_frame(self)
        self.wait(max(float(plan.get("tail") or 0.0), 1.0 / config.frame_rate))
