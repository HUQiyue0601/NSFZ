"""The chain state machine.

A session keeps the *end state* of its last clip as plain object specs.  When a
new clip is appended, those specs are injected as ``initial`` objects, so clip
N's first frame is exactly clip N-1's last frame — without pickling a live
manim Scene (which is not serialisable because the camera holds Cairo state).
"""

from __future__ import annotations

import copy

from .spec import INTRINSIC_TYPES, normalize_object  # noqa: F401  (re-export)

#: Ops that mutate the persistent state.
_MUTATING = {"move", "shift", "scale", "rotate", "color", "fade_out", "morph"}

_SHAPE_TYPES = {"rect", "circle", "ellipse", "polygon", "line", "arrow", "brace", "dot"}


class ChainError(RuntimeError):
    pass


def apply_step(objects: dict[str, dict], step: dict) -> None:
    """Apply one normalised step's *end state* to ``objects`` (id -> spec)."""
    op = step["op"]
    if op == "wait":
        return
    if op == "group":
        for child in step["steps"]:
            apply_step(objects, child)
        return
    if op not in _MUTATING:
        return

    target = step["target"]
    obj = objects.get(target)
    if obj is None:
        raise ChainError(f"step {op!r} targets unknown object {target!r}")

    if op == "fade_out":
        if obj["type"] == "axes":
            dependents = [
                other["id"]
                for other in objects.values()
                if other["type"] == "plot" and other.get("axes") == target
            ]
            if dependents:
                raise ChainError(
                    f"cannot fade out axes {target!r}: plot(s) {dependents} still "
                    "reference it; fade out the plot first"
                )
        objects.pop(target, None)
        return

    if op == "move":
        obj["at"] = list(step["to"])
        if obj["type"] in INTRINSIC_TYPES:
            # An explicit move gives the object an absolute bounding-box centre.
            obj["placed"] = True
    elif op == "shift":
        by = step["by"]
        obj["at"] = [obj["at"][0] + by[0], obj["at"][1] + by[1]]
    elif op == "scale":
        obj["scale"] = float(obj["scale"]) * float(step["factor"])
    elif op == "rotate":
        obj["rotation"] = float(obj["rotation"]) + float(step["degrees"])
    elif op == "color":
        obj["style"]["color"] = step["color"]
        if obj["type"] in _SHAPE_TYPES:
            obj["style"]["fill_color"] = step["color"]
        elif obj["type"] == "bullets":
            # ``set_color`` recolours the bullet dots too, so the replay must
            # remember that or the final rebuilt frame would snap back.
            obj["style"]["bullet_color"] = step["color"]
        elif obj["type"] == "axes":
            # Same for axes tick labels / axis labels.
            obj["style"]["label_color"] = step["color"]
    elif op == "morph":
        new_obj = copy.deepcopy(step["to_object"])
        new_obj["id"] = target
        new_obj["initial"] = False
        if not step.get("has_at"):
            new_obj["at"] = list(obj["at"])
        if new_obj["type"] in INTRINSIC_TYPES:
            # A morph always places the replacement at an absolute anchor (the
            # source's position, or the explicit ``to.at``).
            new_obj["placed"] = True
        # Keep the object's slot in the ordering.
        objects[target] = new_obj


def apply_steps(objects: dict[str, dict], steps: list[dict]) -> dict[str, dict]:
    state = {oid: copy.deepcopy(spec) for oid, spec in objects.items()}
    for step in steps:
        apply_step(state, step)
    return state


def inject_initial(raw_objects: list[dict]) -> list[dict]:
    """Mark stored objects so the next clip pre-places them without animation."""
    result = []
    for obj in raw_objects:
        copy = dict(obj)
        copy["initial"] = True
        result.append(copy)
    return result
