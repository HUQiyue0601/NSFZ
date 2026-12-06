"""关联强度定标的随机样本单元测试：档位归一、关系映射、去重取最高档、旧落盘迁移。"""
from __future__ import annotations

import copy
import math

import pytest

from fz_ctx_manager.graph_builder import (
    RELATION_WEIGHTS, normalize_weight, _RELATION_ALIASES, _migrate_legacy_graph,
)


def test_every_relation_has_ordered_levels():
    for rel, levels in RELATION_WEIGHTS.items():
        assert levels == tuple(sorted(levels))
        assert all(0 < v <= 1 for v in levels)
    assert set(RELATION_WEIGHTS) == {"prerequisite", "contains", "applies",
                                     "similar", "contrast_value", "relates"}
    assert _RELATION_ALIASES["contrasts"] == "contrast_value"


def test_normalize_weight_random_inputs(rng):
    for _ in range(300):
        rel = rng.choice(list(RELATION_WEIGHTS))
        allowed = RELATION_WEIGHTS[rel]
        # 任意实数输入 → 必落在合法档位，且是最近档
        raw = rng.uniform(-5, 5)
        got = normalize_weight(rel, raw)
        assert got in allowed
        assert abs(got - raw) == min(abs(a - raw) for a in allowed) or math.isclose(
            abs(got - raw), min(abs(a - raw) for a in allowed))


def test_normalize_weight_garbage_inputs():
    mid_garbage = [None, "", "abc", {}, [], float("nan"), complex(1, 2), "nan", "NaN"]
    for rel in RELATION_WEIGHTS:
        allowed = RELATION_WEIGHTS[rel]
        mid = allowed[len(allowed) // 2]
        for g in mid_garbage:
            assert normalize_weight(rel, g) == mid, (rel, g)
        # ±inf（含字符串形式）按方向截断到端点档，而非中间档
        for g in (float("inf"), "inf", "Infinity", "1e999"):
            assert normalize_weight(rel, g) == allowed[-1], (rel, g)
        for g in (-float("inf"), "-inf", "-Infinity", "-1e999"):
            assert normalize_weight(rel, g) == allowed[0], (rel, g)


def test_normalize_weight_tie_breaking_deterministic():
    # 恰好等距的中点：结果确定（重复调用一致）。浮点噪声可能使"数学中点"略偏一侧，
    # 故只断言落在相邻两档之一且完全确定；精确可表示的中点 0.75 断言取较低档。
    for rel, mid in [("similar", 0.2), ("similar", 0.4),
                     ("similar", 0.6), ("similar", 0.8)]:
        allowed = RELATION_WEIGHTS[rel]
        i = min(range(len(allowed) - 1),
                key=lambda j: abs((allowed[j] + allowed[j + 1]) / 2 - mid))
        pair = {allowed[i], allowed[i + 1]}
        outs = {normalize_weight(rel, mid) for _ in range(50)}
        assert len(outs) == 1 and outs <= pair
        # 中点两侧无穷小扰动分别落到相邻两档（最近档语义）
        lo, hi = sorted(pair)
        assert normalize_weight(rel, math.nextafter(mid, -math.inf)) == lo
        assert normalize_weight(rel, math.nextafter(mid, math.inf)) == hi
    for rel in ("prerequisite", "contains", "applies"):
        for _ in range(20):
            assert normalize_weight(rel, 0.75) == 0.5  # 精确中点取较低档
        assert normalize_weight(rel, math.nextafter(0.75, -math.inf)) == 0.5
        assert normalize_weight(rel, math.nextafter(0.75, math.inf)) == 1.0


def test_normalize_weight_unknown_relation_fallback():
    # 未知关系兜底 (0.5,)：任何输入都归 0.5（调用方已先把未知 relation 映射为 relates）
    for raw in (None, 0.9, "abc", float("nan"), float("inf")):
        assert normalize_weight("bogus", raw) == 0.5


def test_normalize_weight_exact_levels_unchanged():
    for rel, allowed in RELATION_WEIGHTS.items():
        for v in allowed:
            assert normalize_weight(rel, v) == v
            assert normalize_weight(rel, str(v)) == v  # 字符串数字也接受


def test_binary_relations_snap(rng):
    for rel in ("prerequisite", "contains", "applies"):
        for _ in range(50):
            v = rng.uniform(0, 1)
            got = normalize_weight(rel, v)
            assert got in (0.5, 1.0)
            # 恰好中点 0.75 取较低档（与 tie-breaking 约定一致）
            assert got == (1.0 if v > 0.75 else 0.5)


def test_migrate_legacy_graph_random(rng):
    # 随机构造旧落盘：contrasts/未知关系混杂、weight 恒 1.0 或非法值、同键重复
    rels_old = ["prerequisite", "contains", "applies", "contrasts", "relates", "bogus"]
    n_nodes = rng.randint(2, 6)
    raw_edges = []
    for _ in range(rng.randint(5, 30)):
        a, b = rng.sample(range(n_nodes), 2)
        rel = rng.choice(rels_old)
        w = rng.choice([1.0, 1.0, 1.0, None, "abc", 0.42])
        raw_edges.append({"source": f"n{a}", "target": f"n{b}", "relation": rel,
                          "weight": w, "evidence": rand_ev(rng)})
    legacy = {"status": "done", "book": {"title": "t", "session_id": "s"},
              "nodes": [{"id": f"n{i}"} for i in range(n_nodes)], "edges": raw_edges}
    snapshot = copy.deepcopy(legacy)
    out = _migrate_legacy_graph(legacy)
    assert legacy == snapshot  # 不改写入参（落盘缓存不被污染）
    assert out is not legacy
    seen = set()
    for e in out["edges"]:
        assert e["relation"] in RELATION_WEIGHTS
        assert e["weight"] in RELATION_WEIGHTS[e["relation"]]
        k = (e["source"], e["target"], e["relation"])
        assert k not in seen  # 迁移后同键唯一
        seen.add(k)
    # 旧 contrasts 边必须全部变成 contrast_value，且旧 1.0 → 0.9
    old_cv = [e for e in raw_edges if e["relation"] == "contrasts" and e["weight"] == 1.0]
    if old_cv:
        assert any(e["relation"] == "contrast_value" and e["weight"] == 0.9
                   for e in out["edges"])
    assert all(e["relation"] != "contrasts" for e in out["edges"])
    # 非图数据原样返回
    assert _migrate_legacy_graph(None) is None
    assert _migrate_legacy_graph({"status": "running"}) == {"status": "running"}


def rand_ev(rng):
    return "".join(rng.choices("abcdefg原文依据", k=rng.randint(0, 8)))


def test_migrate_legacy_dedup_keeps_highest():
    legacy = {"edges": [
        {"source": "n1", "target": "n2", "relation": "contrasts", "weight": 1.0, "evidence": ""},
        {"source": "n1", "target": "n2", "relation": "contrast_value", "weight": 0.3, "evidence": "b"},
        {"source": "n1", "target": "n2", "relation": "similar", "weight": 1.0, "evidence": ""},
    ]}
    out = _migrate_legacy_graph(legacy)
    by_rel = {e["relation"]: e for e in out["edges"]}
    assert by_rel["contrast_value"]["weight"] == 0.9  # 1.0 与 0.3 归一后取最高
    assert by_rel["contrast_value"]["evidence"] == "b"  # 胜者无依据→从败者回填
    assert by_rel["similar"]["weight"] == 0.9
    assert len(out["edges"]) == 2


@pytest.mark.asyncio
async def test_dedup_keeps_highest_and_backfills_evidence(tmp_path, rng):
    """端到端：同键跨章重复边取最高档；胜者无 evidence 时从败者回填。"""
    import json as _json
    from fz_ctx_manager.graph_builder import GraphBuilder
    from fz_ctx_manager.models import ModelRegistry, ModelConfig
    from fz_ctx_manager.sessions import SessionManager
    from fz_ctx_manager.storage import JsonStore
    from fz_ctx_manager.books import parse_txt_md
    from conftest import MockServer, rand_book_md

    # 两章书；mock 对每章都返回同一对节点、同 relation、不同档位/evidence。
    # similar 两条顺序随机：覆盖"先到高档无依据/后到高档无依据"两个回填方向。
    md, _ = rand_book_md(rng, chapters=2)
    book, _assets = parse_txt_md(md.encode(), "dedup.md")
    nodes = [{"key": "a", "label": "甲", "type": "concept", "summary": "s"},
             {"key": "b", "label": "乙", "type": "concept", "summary": "s"}]
    sim_pair = [
        {"source": "a", "target": "b", "relation": "similar", "weight": 0.9, "evidence": ""},
        {"source": "a", "target": "b", "relation": "similar", "weight": 0.3, "evidence": "低档有依据"},
    ]
    rng.shuffle(sim_pair)
    edges = sim_pair + [
        {"source": "a", "target": "b", "relation": "contrast_value", "weight": 0.5, "evidence": "高档有依据"},
        {"source": "a", "target": "b", "relation": "contrast_value", "weight": 0.5, "evidence": ""},
    ]
    script = [{"match": "抽取知识点",
               "content": _json.dumps({"nodes": nodes, "edges": edges}, ensure_ascii=False)},
              # 第二阶段（全书连结）显式返回空边：不依赖"解析失败被容错吞掉"这个巧合
              {"match": "全书节点索引", "content": '{"edges": []}'}]
    srv = MockServer(script).start()
    models = None
    try:
        store = JsonStore(tmp_path)
        sessions = SessionManager(store)
        s = await sessions.create("dedup")
        await sessions.attach_book(s.id, book)
        models = ModelRegistry(store)
        await models.add(ModelConfig(id="mock", name="mock", base_url=srv.base_url))
        gb = GraphBuilder(models, sessions)
        task = gb.start(s.id, "mock", concurrency=2)
        await task._task
        assert task.status == "done", task.error
        by_rel = {e["relation"]: e for e in task.result["edges"]}
        assert len(task.result["edges"]) == 2  # 同键去重
        assert by_rel["similar"]["weight"] == 0.9
        assert by_rel["similar"]["evidence"] == "低档有依据"  # 高档无依据→回填
        assert by_rel["contrast_value"]["weight"] == 0.5
        assert by_rel["contrast_value"]["evidence"] == "高档有依据"  # 并列保留先出现者
    finally:
        if models is not None:
            await models.aclose()
        srv.stop()


@pytest.mark.asyncio
async def test_latest_result_migrates_old_stored_graph(tmp_path, rng):
    """重启后（内存无任务）latest_result 走落盘路径：旧 JSON 必须迁移到 v0.2 契约。"""
    from fz_ctx_manager.graph_builder import GraphBuilder
    from fz_ctx_manager.models import ModelRegistry
    from fz_ctx_manager.sessions import SessionManager
    from fz_ctx_manager.storage import JsonStore

    store = JsonStore(tmp_path)
    sessions = SessionManager(store)
    s = await sessions.create("legacy")
    n_nodes = rng.randint(2, 5)
    old_edges = []
    for _ in range(rng.randint(4, 15)):
        a, b = rng.sample(range(n_nodes), 2)
        old_edges.append({"source": f"n{a}", "target": f"n{b}",
                          "relation": rng.choice(["contrasts", "prerequisite", "relates"]),
                          "weight": 1.0, "evidence": rand_ev(rng)})
    legacy = {"status": "done", "book": {"title": "old", "session_id": s.id},
              "nodes": [{"id": f"n{i}", "label": f"L{i}"} for i in range(n_nodes)],
              "edges": old_edges}
    await store.save(f"graph-{s.id}", legacy)
    # 模拟重启：全新 store/builder，内存无任务
    store2 = JsonStore(tmp_path)
    sessions2 = SessionManager(store2)
    await sessions2.init()
    models2 = ModelRegistry(store2)
    gb = GraphBuilder(models2, sessions2)
    try:
        got = await gb.latest_result(s.id)
        assert got is not None and got["status"] == "done"
        seen = set()
        for e in got["edges"]:
            assert e["relation"] in RELATION_WEIGHTS
            assert e["weight"] in RELATION_WEIGHTS[e["relation"]]
            k = (e["source"], e["target"], e["relation"])
            assert k not in seen
            seen.add(k)
        assert all(e["relation"] != "contrasts" for e in got["edges"])
        # 落盘原文件未被改写（读取迁移不污染存储）
        raw = await store2.load(f"graph-{s.id}")
        assert raw == legacy
        # 无图会话返回 None
        s2 = await sessions2.create("empty")
        assert await gb.latest_result(s2.id) is None
    finally:
        await models2.aclose()