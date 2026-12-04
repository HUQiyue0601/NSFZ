from pathlib import Path

import pytest

from kviz import SpecError
from kviz.build import estimate_text_width, wrap_cjk
from kviz.expr import ExpressionError, compile_expression, sample_expression
from kviz.spec import normalize_object, normalize_spec, to_raw
from kviz.theme import resolve_theme


THEME = resolve_theme("paper")


def test_default_position_is_canvas_centre():
    plan = normalize_spec({"objects": [{"id": "a", "type": "text", "text": "x"}]})
    assert plan["objects"][0]["at"] == [540, 360]


def test_duplicate_id_is_rejected():
    with pytest.raises(SpecError, match="duplicate object id"):
        normalize_spec({
            "objects": [
                {"id": "a", "type": "text", "text": "x"},
                {"id": "a", "type": "circle", "r": 10},
            ]
        })


def test_unknown_type_lists_supported_types():
    with pytest.raises(SpecError, match="type must be one of"):
        normalize_spec({"objects": [{"id": "a", "type": "sparkle"}]})


def test_step_target_must_exist():
    with pytest.raises(SpecError, match="known ids"):
        normalize_spec({
            "objects": [{"id": "a", "type": "text", "text": "x"}],
            "steps": [{"op": "write", "target": "nope"}],
        })


def test_odd_canvas_rejected():
    with pytest.raises(SpecError, match="even"):
        normalize_spec({"canvas": {"width": 1081, "height": 720}})


def test_colour_tokens_resolve_to_hex():
    plan = normalize_spec({
        "objects": [{"id": "a", "type": "text", "text": "x", "color": "accent"}]
    })
    assert plan["objects"][0]["style"]["color"] == THEME.colors["accent"]


def test_image_asset_missing_is_reported(tmp_path):
    with pytest.raises(SpecError, match="does not exist"):
        normalize_spec({"objects": [{"id": "i", "type": "image", "src": "missing.png"}]},
                       base_dir=tmp_path)


def test_wrap_cjk_breaks_long_text():
    wrapped = wrap_cjk("这是一段很长的中文文本" * 4, 40, 200)
    assert "\n" in wrapped
    assert all(not line.startswith("，") for line in wrapped.split("\n"))
    assert max(estimate_text_width(line, 40) for line in wrapped.split("\n")) <= 240


def test_expression_safety():
    func = compile_expression("sin(x) + 2*x")
    assert abs(func(0.0)) < 1e-12
    with pytest.raises(ExpressionError):
        compile_expression("__import__('os').system('echo hi')")
    with pytest.raises(ExpressionError):
        compile_expression("x.real")
    with pytest.raises(ExpressionError):
        compile_expression("open('/etc/passwd')")


def test_sample_expression_skips_non_finite():
    points = sample_expression("1/x", -1, 1, 3)
    assert all(abs(y) < 1e9 for _, y in points)


def test_to_raw_roundtrip_for_all_object_types():
    objects = [
        {"id": "t", "type": "text", "text": "中文标题", "size": "title", "at": [100, 100],
         "weight": "bold", "max_width": 600, "align": "left"},
        {"id": "m", "type": "math", "tex": [r"a^2", r"b^2"], "at": [300, 300]},
        {"id": "b", "type": "bullets", "items": ["一", "二"], "at": [100, 200]},
        {"id": "r", "type": "rect", "w": 200, "h": 100, "at": [200, 200],
         "fill_opacity": 0.2, "radius": 8},
        {"id": "c", "type": "circle", "r": 40, "at": [100, 100]},
        {"id": "e", "type": "ellipse", "w": 100, "h": 50, "at": [100, 100]},
        {"id": "p", "type": "polygon", "points": [[0, 0], [100, 0], [0, 100]]},
        {"id": "l", "type": "line", "from": [10, 10], "to": [100, 100], "dashed": True},
        {"id": "ar", "type": "arrow", "from": [10, 10], "to": [100, 100], "tip_size": 20},
        {"id": "br", "type": "brace", "from": [0, 0], "to": [100, 0], "label": "长度"},
        {"id": "d", "type": "dot", "r": 6, "at": [50, 50]},
        {"id": "ax", "type": "axes", "at": [500, 400], "w": 400, "h": 300},
        {"id": "pl", "type": "plot", "axes": "ax", "expr": "x^2", "domain": [-2, 2]},
        {"id": "bc", "type": "bar_chart", "values": [1, 2], "labels": ["甲", "乙"]},
    ]
    plan = normalize_spec({"objects": objects})
    for obj in plan["objects"]:
        raw = to_raw(obj)
        again = normalize_object(raw, THEME, 0, Path.cwd())
        assert again == obj, obj["id"]

    # normalising twice is idempotent
    plan2 = normalize_spec({"objects": [to_raw(o) for o in plan["objects"]]})
    assert plan2["objects"] == plan["objects"]
