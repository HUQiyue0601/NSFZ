"""Randomised (seeded) tests: no hand-picked sample specs.

The goal is to prove the DSL, the state machine and the render pipeline behave
for *arbitrary* combinations, not only for the curated demo clips.
"""

from __future__ import annotations

import json
import math
import random

import pytest

from kviz.session import Session
from kviz.spec import INTRINSIC_TYPES, SpecError, normalize_spec, to_raw
from kviz.state import apply_steps

CJK = "知识可视化函数坐标面积分数证明曲线柱状数据关系几何"
ASCII = "ABCxyz012"
COLORS = ["text", "muted", "accent", "accent2", "math", "shape", "good", "bad"]
EXPRS = ["sin(x)", "x^2", "x^3/8", "exp(-x^2)", "clamp(x, -1, 1)", "abs(x)-1"]


def _word(rng: random.Random, length: int | None = None) -> str:
    length = length or rng.randint(2, 9)
    return "".join(
        rng.choice(CJK) if rng.random() < 0.7 else rng.choice(ASCII)
        for _ in range(length)
    )


def _point(rng: random.Random, canvas: dict) -> list[float]:
    return [rng.randint(40, canvas["width"] - 40), rng.randint(40, canvas["height"] - 40)]


def _canvas(rng: random.Random) -> dict:
    return {
        "width": rng.choice([320, 480, 640]),
        "height": rng.choice([180, 270, 360]),
        "fps": rng.choice([15, 30]),
    }


def _objects(rng: random.Random, canvas: dict) -> list[dict]:
    objects: list[dict] = []
    has_axes = False
    for index in range(rng.randint(2, 4)):
        oid = f"o{index}"
        kind = rng.choice(
            ["text", "text", "bullets", "rect", "circle", "polygon",
             "line", "arrow", "dot", "axes", "plot", "bar_chart"]
        )
        if kind == "plot" and not has_axes:
            objects.append(
                {"id": "ax0", "type": "axes", "at": _point(rng, canvas),
                 "w": rng.randint(200, 420), "h": rng.randint(140, 300),
                 "x_range": [-3, 3], "y_range": [-2, 2],
                 "x_step": 1, "y_step": 1, "numbers": rng.random() < 0.5}
            )
            has_axes = True
            kind = "plot"
        if kind == "axes":
            has_axes = True
            objects.append(
                {"id": oid, "type": "axes", "at": _point(rng, canvas),
                 "w": rng.randint(180, 400), "h": rng.randint(120, 280),
                 "x_range": [-rng.randint(2, 4), rng.randint(2, 4)],
                 "y_range": [-rng.randint(1, 3), rng.randint(1, 3)],
                 "x_step": rng.choice([1, 2]), "y_step": rng.choice([1, 2]),
                 "numbers": rng.random() < 0.5,
                 "color": rng.choice(COLORS)}
            )
        elif kind == "plot":
            axes_id = next(o["id"] for o in objects if o["type"] == "axes")
            objects.append(
                {"id": oid, "type": "plot", "axes": axes_id,
                 "expr": rng.choice(EXPRS), "domain": [-2, 2],
                 "color": rng.choice(COLORS), "samples": rng.choice([16, 60])}
            )
        elif kind == "text":
            objects.append(
                {"id": oid, "type": "text", "text": _word(rng),
                 "at": _point(rng, canvas),
                 "font_px": rng.choice([28, 36, 44, 60]),
                 "color": rng.choice(COLORS),
                 "align": rng.choice(["center", "left", "right"]),
                 "rotation": rng.choice([0, 0, 0, 15]),
                 "scale": rng.choice([1.0, 1.0, 0.8, 1.2])}
            )
        elif kind == "bullets":
            objects.append(
                {"id": oid, "type": "bullets",
                 "items": [_word(rng, rng.randint(2, 5)) for _ in range(rng.randint(2, 3))],
                 "at": _point(rng, canvas), "align": "left",
                 "font_px": rng.choice([28, 36]), "gap_px": rng.choice([12, 24]),
                 "bullet_color": rng.choice(COLORS)}
            )
        elif kind in ("rect", "circle", "ellipse", "dot"):
            obj = {"id": oid, "type": kind, "at": _point(rng, canvas),
                   "color": rng.choice(COLORS),
                   "rotation": rng.choice([0, 0, 10, -20])}
            if kind in ("rect", "ellipse"):
                obj.update(w=rng.randint(30, 180), h=rng.randint(20, 120))
                obj["fill_opacity"] = rng.choice([0, 0.15, 0.35])
            elif kind == "circle":
                obj.update(r=rng.randint(10, 60), fill_opacity=rng.choice([0, 0.2]))
            else:
                obj["r"] = rng.randint(3, 12)
            objects.append(obj)
        elif kind == "polygon":
            objects.append(
                {"id": oid, "type": "polygon",
                 "points": [_point(rng, canvas) for _ in range(rng.randint(3, 5))],
                 "color": rng.choice(COLORS), "stroke_px": rng.choice([2, 4, 6]),
                 "fill_opacity": rng.choice([0, 0.1])}
            )
        elif kind in ("line", "arrow"):
            obj = {"id": oid, "type": kind, "from": _point(rng, canvas),
                   "to": _point(rng, canvas), "color": rng.choice(COLORS),
                   "stroke_px": rng.choice([2, 4, 6])}
            if kind == "arrow":
                obj["tip_size"] = rng.choice([10, 18])
            objects.append(obj)
        else:  # bar_chart
            n = rng.randint(2, 4)
            objects.append(
                {"id": oid, "type": "bar_chart",
                 "values": [rng.randint(0, 10) for _ in range(n)],
                 "labels": [_word(rng, 1) for _ in range(n)],
                 "at": _point(rng, canvas), "w": rng.randint(200, 420),
                 "h": rng.randint(120, 260), "color": rng.choice(COLORS),
                 "show_values": rng.random() < 0.5}
            )
    return objects


def _steps(rng: random.Random, objects: list[dict]) -> list[dict]:
    steps: list[dict] = []
    visible: list[str] = []
    for obj in objects:
        reveal = rng.choice(["write", "create", "fade_in"])
        step = {"op": reveal, "target": obj["id"]}
        if reveal == "write" and rng.random() < 0.3 and obj["type"] in ("text", "bullets"):
            step["stagger"] = rng.choice([0.1, 0.25])
        if reveal == "fade_in":
            step["shift"] = [0, rng.choice([-20, 0, 20])]
        step["run_time"] = rng.choice([0.25, 0.4, 0.6])
        steps.append(step)
        visible.append(obj["id"])
        if rng.random() < 0.3:
            steps.append({"op": "wait", "seconds": rng.choice([0.1, 0.25, 0.4])})

    intrinsics = {o["id"] for o in objects if o["type"] in INTRINSIC_TYPES}
    for _ in range(rng.randint(2, 5)):
        target = rng.choice(visible)
        choice = rng.random()
        if choice < 0.25:
            steps.append({"op": "shift", "target": target,
                          "by": [rng.randint(-40, 40), rng.randint(-30, 30)]})
        elif choice < 0.45:
            steps.append({"op": "move", "target": target, "to": _point(rng, {"width": 640, "height": 360})})
        elif choice < 0.6:
            steps.append({"op": "color", "target": target, "color": rng.choice(COLORS)})
        elif choice < 0.7:
            steps.append({"op": "scale", "target": target, "factor": rng.choice([0.8, 1.2])})
        elif choice < 0.8:
            steps.append({"op": "rotate", "target": target, "degrees": rng.choice([-20, 20])})
        elif choice < 0.9:
            steps.append({"op": "highlight", "target": target,
                          "color": rng.choice(COLORS)})
        else:
            other = rng.choice(visible)
            steps.append({"op": "group", "lag_ratio": rng.choice([0.0, 0.2]), "steps": [
                {"op": "color", "target": target, "color": rng.choice(COLORS)},
                {"op": "shift", "target": other, "by": [rng.randint(-20, 20), 0]},
            ]})
    # optional fade-out of a non-intrinsic object, keeping at least one visible
    plot_axes = {o["axes"] for o in objects if o["type"] == "plot"}
    candidates = [
        i for i in visible
        if i not in intrinsics and i not in plot_axes
    ]
    if candidates and rng.random() < 0.4 and len(visible) > 1:
        steps.append({"op": "fade_out", "target": rng.choice(candidates)})
    return steps


def random_spec(seed: int) -> dict:
    rng = random.Random(seed)
    canvas = _canvas(rng)
    objects = _objects(rng, canvas)
    return {
        "canvas": canvas,
        "theme": rng.choice(["paper", "night"]),
        "objects": objects,
        "steps": _steps(rng, objects),
        "tail": rng.choice([0.0, 0.1, 0.3]),
    }


@pytest.mark.parametrize("seed", range(40))
def test_random_specs_normalise_and_roundtrip(seed):
    spec = random_spec(seed)
    plan = normalize_spec(spec)
    assert plan["objects"], seed
    state = apply_steps({o["id"]: o for o in plan["objects"]}, plan["steps"])
    assert state, seed
    raws = [to_raw(o) for o in plan["objects"]]
    again_objs = normalize_spec({"objects": raws, "steps": []})["objects"]
    for obj, again in zip(plan["objects"], again_objs):
        assert again["type"] == obj["type"]
        assert again["at"] == obj["at"]
        assert again.get("placed") == obj.get("placed")
        for coord in again["at"]:
            assert math.isfinite(coord)
    # state must be replayable as the next clip's initial objects
    replay = normalize_spec({
        "objects": [to_raw(o) for o in state.values()],
        "steps": [],
    })
    assert [o["id"] for o in replay["objects"]] == list(state)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda s: s["objects"][0].update(type="hologram"),
        lambda s: s["objects"][0].update(id="bad id!"),
        lambda s: s["steps"].append({"op": "write", "target": "missing"}),
        lambda s: s["steps"].append({"op": "explode", "target": s["objects"][0]["id"]}),
        lambda s: s["objects"][0].update(color="definitely-not-a-colour"),
        lambda s: s["canvas"].update(width=321),
        lambda s: s["objects"][0].update(opacity="lots"),
        lambda s: s["steps"].append({"op": "wait", "seconds": -1}),
    ],
)
def test_malformed_specs_raise_spec_error(mutation):
    spec = random_spec(12345)
    mutation(spec)
    with pytest.raises(SpecError):
        normalize_spec(spec)


@pytest.mark.slow
@pytest.mark.parametrize("seed", [7, 19, 31])
def test_random_specs_render_and_chain(seed, home):
    """End-to-end: render two random clips and verify the pixel-exact seam."""
    spec = random_spec(seed)
    session = Session.create(
        f"random{seed}",
        root=home,
        canvas={
            "width": 320,
            "height": 180,
            "fps": 15,
        },
        theme=spec["theme"],
    )
    canvas = session.data["canvas"]
    # Re-generate geometry for this smaller canvas so nothing lands off-screen.
    spec = random_spec(seed)
    spec["canvas"] = {"width": 320, "height": 180, "fps": 15}

    first = session.add_clip(
        {"objects": spec["objects"], "steps": spec["steps"], "tail": 0.2},
        quality="low",
        formats=["webm"],
    )
    assert first["transparent"] is True
    assert first["duration"] > 0

    # Second random clip: reveal one new object, then animate inherited ones.
    new_spec = random_spec(seed + 1000)
    inherited_ids = [o["id"] for o in session.data["state"]["objects"]]
    candidates = [o for o in new_spec["objects"] if o["type"] != "plot"] or new_spec["objects"]
    new_objects = [dict(candidates[0], id="newcomer")]
    second = session.add_clip(
        {
            "objects": new_objects,
            "steps": [{"op": "write", "target": new_objects[0]["id"]}]
            + [
                {"op": "shift", "target": sid, "by": [5, 0]}
                for sid in inherited_ids[:1]
            ],
        },
        quality="low",
        formats=["webm"],
    )
    assert second["chain"]["identical"] is True
    assert session.verify_chain()["ok"] is True
    # manifest must be JSON-serialisable and consistent
    manifest = session.manifest("0001")
    json.dumps(manifest, ensure_ascii=False)
    assert abs(manifest["frame_count"] - manifest["duration"] * manifest["fps"]) <= 1
