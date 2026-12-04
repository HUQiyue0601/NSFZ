
from kviz.spec import normalize_spec
from kviz.state import apply_steps


def plan_with(objects, steps):
    return normalize_spec({"objects": objects, "steps": steps})


def test_transform_ops_update_state():
    plan = plan_with(
        [{"id": "box", "type": "rect", "w": 100, "h": 60, "at": [100, 100]}],
        [
            {"op": "move", "target": "box", "to": [200, 150]},
            {"op": "shift", "target": "box", "by": [10, -5]},
            {"op": "scale", "target": "box", "factor": 2},
            {"op": "rotate", "target": "box", "degrees": 30},
            {"op": "color", "target": "box", "color": "#112233"},
        ],
    )
    state = apply_steps({o["id"]: o for o in plan["objects"]}, plan["steps"])
    box = state["box"]
    assert box["at"] == [210, 145]
    assert box["scale"] == 2
    assert box["rotation"] == 30
    assert box["style"]["color"] == "#112233"
    assert box["style"]["fill_color"] == "#112233"


def test_fade_out_removes_from_state():
    plan = plan_with(
        [{"id": "t", "type": "text", "text": "bye"}],
        [{"op": "fade_out", "target": "t"}],
    )
    state = apply_steps({o["id"]: o for o in plan["objects"]}, plan["steps"])
    assert state == {}


def test_morph_replaces_object_and_keeps_position():
    plan = plan_with(
        [{"id": "eq", "type": "math", "tex": "a-b", "at": [300, 200]}],
        [{"op": "morph", "target": "eq", "to": {"type": "math", "tex": "(a+b)(a-b)"}}],
    )
    state = apply_steps({o["id"]: o for o in plan["objects"]}, plan["steps"])
    assert state["eq"]["tex"] == ["(a+b)(a-b)",]
    assert state["eq"]["at"] == [300, 200]


def test_morph_with_explicit_position():
    plan = plan_with(
        [{"id": "eq", "type": "math", "tex": "a-b", "at": [300, 200]}],
        [{"op": "morph", "target": "eq", "to": {"type": "math", "tex": "x", "at": [10, 20]}}],
    )
    state = apply_steps({o["id"]: o for o in plan["objects"]}, plan["steps"])
    assert state["eq"]["at"] == [10, 20]


def test_group_applies_children_in_order():
    plan = plan_with(
        [{"id": "t", "type": "text", "text": "x"}],
        [{"op": "group", "steps": [
            {"op": "shift", "target": "t", "by": [10, 0]},
            {"op": "shift", "target": "t", "by": [0, 10]},
        ]}],
    )
    state = apply_steps({o["id"]: o for o in plan["objects"]}, plan["steps"])
    assert state["t"]["at"] == [550, 370]


def test_emphasis_ops_do_not_change_state():
    plan = plan_with(
        [{"id": "t", "type": "text", "text": "x", "at": [10, 10]}],
        [{"op": "highlight", "target": "t"},
         {"op": "indicate", "target": "t"},
         {"op": "circumscribe", "target": "t"}],
    )
    state = apply_steps({o["id"]: o for o in plan["objects"]}, plan["steps"])
    assert state["t"]["at"] == [10, 10]
