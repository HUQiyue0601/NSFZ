import numpy as np

from kviz.build import build_context, estimate_text_width, wrap_cjk
from kviz.spec import normalize_spec


def _plan(objects, canvas=None):
    return normalize_spec({"canvas": canvas or {"width": 1080, "height": 720, "fps": 30},
                           "objects": objects})


def test_bullet_dots_use_pixel_radius():
    """Regression: radius passed as manim units made giant circles."""
    plan = _plan([{"id": "b", "type": "bullets", "items": ["第一点", "第二点"],
                   "at": [100, 200], "align": "left", "font_px": 44}])
    ctx = build_context(plan)
    group = ctx.build(plan["objects"][0])
    dot = group.submobjects[0].submobjects[0]
    # unit = 10.8 / 1080 = 0.01; radius = 44 * 0.1 * 0.01 = 0.044
    assert 0.02 < dot.width < 0.2, dot.width
    assert group.width < 6.0, group.width
    # `align: left` anchors at design x=100 → (100 - 540) * 0.01 = -4.4 units
    assert abs(float(group.get_left()[0]) - (-4.4)) < 0.15


def test_text_fits_inside_canvas():
    plan = _plan([{"id": "t", "type": "text", "text": "超长标题" * 12,
                   "font_px": 84, "at": [540, 360]}])
    ctx = build_context(plan)
    mob = ctx.build(plan["objects"][0])
    assert mob.width <= 10.0  # 1080px canvas maps to 10.8 units


def test_plot_uses_axes_object():
    plan = _plan([
        {"id": "ax", "type": "axes", "at": [540, 400], "w": 500, "h": 300},
        {"id": "p", "type": "plot", "axes": "ax", "expr": "x^2", "domain": [-2, 2]},
    ])
    ctx = build_context(plan)
    ctx.build(plan["objects"][0])
    curve = ctx.build(plan["objects"][1])
    assert curve.width > 0


def test_plot_is_positioned_by_its_axes_not_the_canvas_centre():
    plan = _plan([
        {"id": "ax", "type": "axes", "at": [540, 435], "w": 500, "h": 300,
         "numbers": False},
        {"id": "p", "type": "plot", "axes": "ax", "expr": "sin(x)",
         "domain": [-3, 3]},
    ])
    ctx = build_context(plan)
    ctx.build_plan()
    # A symmetric function's bounding-box centre is the axes origin.
    assert plan["objects"][1]["placed"] is False
    assert np.allclose(
        ctx.registry["p"].get_center(), ctx.registry["ax"].c2p(0, 0), atol=1e-6
    )


def test_polygon_points_are_absolute_design_coordinates():
    plan = _plan([
        {"id": "tri", "type": "polygon",
         "points": [[100, 300], [300, 300], [100, 150]]},
    ])
    ctx = build_context(plan)
    ctx.build_plan()
    centre = ctx.registry["tri"].get_center()
    unit = ctx.unit
    cx = float(centre[0]) / unit + plan["canvas"]["width"] / 2
    cy = plan["canvas"]["height"] / 2 - float(centre[1]) / unit
    assert abs(cx - 200) < 1e-6 and abs(cy - 225) < 1e-6


def test_animate_steps_honour_run_time():
    plan = normalize_spec({
        "objects": [{"id": "d", "type": "dot", "r": 5}],
        "steps": [{"op": "shift", "target": "d", "by": [10, 0], "run_time": 0.25}],
    })
    ctx = build_context(plan)
    ctx.build_plan()
    anim, wait = ctx.animation(plan["steps"][0])
    assert wait is None
    assert abs(anim.build().run_time - 0.25) < 1e-9


def test_cjk_wrap_keeps_lines_within_width():
    wrapped = wrap_cjk("这是一段用于测试换行的中文文本" * 3, 40, 220)
    for line in wrapped.split("\n"):
        assert estimate_text_width(line, 40) <= 250
