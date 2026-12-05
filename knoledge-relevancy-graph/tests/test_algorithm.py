"""图索引与算法随机样本测试：枢纽罚、闭包、距离场、教学链不变量。"""
from __future__ import annotations

import math
import random
import tempfile
from pathlib import Path

import pytest

from kgraph.annotations import AnnotationStore
from kgraph.config import AlgoParams
from kgraph.distance import build_field, hop_cost, jaccard, k_shortest_routes, prefer_route
from kgraph.graph_index import build_index
from kgraph.retrieval import RetrievalEngine, MODES
from kgraph.storage import JsonStore

from conftest import rand_graph, rand_chain_graph, rand_annotations


def _svc(tmp_path):
    return AnnotationStore(JsonStore(tmp_path))


# ---------- 枢纽罚 ----------

def test_hub_penalty_bounds_random(rng):
    p = AlgoParams()
    for _ in range(50):
        g = build_index("s", rand_graph(rng))
        hp = g.hub_penalties(p.hub_lambda)
        assert set(hp) == set(g.nodes)
        for v in hp.values():
            assert 1.0 - 1e-9 <= v <= 1.0 + p.hub_lambda + 1e-9


def test_hub_penalty_exempts_tight_clusters(rng):
    """紧密知识簇（强 similar 互连）应完全豁免；星型枢纽应被罚。"""
    for _ in range(25):
        n = rng.randint(25, 60)
        nodes = [{"id": f"n{i}", "label": f"K{i}", "type": "concept", "summary": "",
                  "sources": [{"chapter": 1, "chunk_id": "c1-1"}]} for i in range(n)]
        edges = []
        h = rng.randint(6, min(12, n // 3))
        for i in range(1, h + 1):
            edges.append({"source": "n0", "target": f"n{i}", "relation": "relates", "weight": 0.9})
        cs = n - 6
        for i in range(cs, n):
            for j in range(i + 1, n):
                edges.append({"source": f"n{i}", "target": f"n{j}", "relation": "similar", "weight": 0.9})
        g = build_index("s", {"nodes": nodes, "edges": edges})
        hp = g.hub_penalties()
        for i in range(cs, n):
            assert abs(hp[f"n{i}"] - 1.0) < 1e-9, "紧密簇应豁免"
        assert hp["n0"] > 1.0, "星型枢纽应被罚"


def test_weighted_clustering_distinguishes_weak_triangles(rng):
    """叶子间只有弱 relates 时，无权聚类会误判为紧密簇，加权应能区分。"""
    nodes = [{"id": f"n{i}", "label": f"K{i}", "type": "concept", "summary": "",
              "sources": [{"chapter": 1, "chunk_id": "c1-1"}]} for i in range(7)]
    strong, weak = [], []
    for i in range(1, 7):
        strong.append({"source": "n0", "target": f"n{i}", "relation": "relates", "weight": 0.9})
        weak.append({"source": "n0", "target": f"n{i}", "relation": "relates", "weight": 0.9})
    for i in range(1, 7):
        for j in range(i + 1, 7):
            strong.append({"source": f"n{i}", "target": f"n{j}", "relation": "similar", "weight": 0.9})
            weak.append({"source": f"n{i}", "target": f"n{j}", "relation": "relates", "weight": 0.1})
    gs = build_index("a", {"nodes": nodes, "edges": strong})
    gw = build_index("b", {"nodes": nodes, "edges": weak})
    assert gs.weighted_clustering("n0") > gw.weighted_clustering("n0") + 0.3


def test_hub_penalty_degenerate_graphs():
    for payload in (
        {"nodes": [{"id": "a", "label": "A"}], "edges": []},
        {"nodes": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}], "edges": []},
        {"nodes": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}],
         "edges": [{"source": "a", "target": "b", "relation": "relates", "weight": 0.5}]},
    ):
        g = build_index("s", payload)
        hp = g.hub_penalties()
        assert all(1.0 <= v <= 2.5 + 1e-9 for v in hp.values())


# ---------- 先修闭包 ----------

@pytest.mark.asyncio
async def test_closure_penetrates_mastered_nodes(tmp_path, rng):
    """已掌握先修不占环位，但必须继续穿透递归找更深的缺口。"""
    for _ in range(20):
        depth = rng.randint(4, 8)
        nodes = [{"id": f"c{i}", "label": f"链{i}", "type": "concept", "summary": "",
                  "sources": [{"chapter": 1, "chunk_id": "c1-1"}]} for i in range(depth)]
        edges = [{"source": f"c{i}", "target": f"c{i+1}", "relation": "prerequisite", "weight": 1.0}
                 for i in range(depth - 1)]
        g = build_index("s", {"nodes": nodes, "edges": edges})
        mastered = {f"c{i}" for i in range(depth) if rng.random() < 0.4}
        mo = lambda x: 1.0 if x in mastered else 0.0
        picked, trunc = g.prereq_closure([f"c{depth-1}"], mo, limit=depth)
        expect = {f"c{i}" for i in range(depth - 1)} - mastered
        assert set(picked) == expect, (mastered, picked, expect)
        assert not trunc


@pytest.mark.asyncio
async def test_closure_limit_and_cycle(rng):
    for _ in range(20):
        payload = rand_chain_graph(rng)
        g = build_index("s", payload)
        seed = rng.choice(list(g.nodes))
        limit = rng.randint(1, 4)
        picked, trunc = g.prereq_closure([seed], lambda x: 0.0, limit=limit)
        assert len(picked) <= limit
        assert len(picked) == len(set(picked))
    # 环状先修不死循环
    nodes = [{"id": x, "label": x.upper(), "type": "concept", "summary": "",
              "sources": [{"chapter": 1, "chunk_id": "c1-1"}]} for x in ("p", "q", "r")]
    edges = [{"source": a, "target": b, "relation": "prerequisite", "weight": 1.0}
             for a, b in (("p", "q"), ("q", "r"), ("r", "p"))]
    g = build_index("c", {"nodes": nodes, "edges": edges})
    picked, _ = g.prereq_closure(["p"], lambda x: 0.0, limit=10)
    assert set(picked) <= {"q", "r"}


# ---------- 距离场 ----------

def test_hop_cost_positive_and_monotone(rng):
    p = AlgoParams()
    for _ in range(300):
        rel = rng.choice(list(p.kappa))
        w = rng.choice([0.1, 0.3, 0.5, 0.7, 0.9, 1.0])
        m = rng.choice([0.0, 0.25, 0.5, 0.75, 1.0])
        c = hop_cost(rel, w, m, False, 1.0, p)
        assert c > 0, "ε 地板保证严格正，杜绝零权环"
        assert math.isfinite(c)
    # 权重越大代价越小
    for rel in p.kappa:
        assert hop_cost(rel, 0.9, 0.5, False, 1.0, p) < hop_cost(rel, 0.3, 0.5, False, 1.0, p)
    # 走向已掌握节点更便宜
    assert hop_cost("similar", 0.7, 1.0, False, 1.0, p) < hop_cost("similar", 0.7, 0.0, False, 1.0, p)
    # 逆向更贵
    assert hop_cost("prerequisite", 1.0, 0.5, True, 1.0, p) > hop_cost("prerequisite", 1.0, 0.5, False, 1.0, p)


def test_distance_not_hop_count(rng):
    """同跳数不同强度的路径，距离必须不同——这是"非步数"的核心。"""
    p = AlgoParams()
    nodes = [{"id": x, "label": x.upper(), "type": "concept", "summary": "",
              "sources": [{"chapter": 1, "chunk_id": "c1-1"}]} for x in ("s", "a", "b", "t1", "t2")]
    edges = [
        {"source": "s", "target": "a", "relation": "prerequisite", "weight": 1.0},
        {"source": "a", "target": "t1", "relation": "prerequisite", "weight": 1.0},
        {"source": "s", "target": "b", "relation": "relates", "weight": 0.5},
        {"source": "b", "target": "t2", "relation": "relates", "weight": 0.5},
    ]
    g = build_index("s", {"nodes": nodes, "edges": edges})
    f = build_field(g, "s", lambda x: 0.5, p)
    assert f.dist["t1"] < f.dist["t2"], "两跳强边应显著近于两跳弱边"
    assert f.dist["t2"] / f.dist["t1"] > 3


def test_distance_field_reachability_random(rng):
    p = AlgoParams()
    for _ in range(40):
        g = build_index("s", rand_graph(rng))
        origin = rng.choice(list(g.nodes))
        f = build_field(g, origin, lambda x: rng.choice([0.0, 0.5, 1.0]), p)
        assert f.dist[origin] == 0.0
        for nid, d in f.dist.items():
            assert d >= 0 and math.isfinite(d)
            path = f.path_to(nid)
            assert path and path[0] == origin and path[-1] == nid
            assert len(path) == len(set(path)), "路径不应有环"
        for nid in g.nodes:
            assert 0.0 <= f.affinity(nid, p.tau) <= 1.0


def test_jaccard_properties(rng):
    for _ in range(100):
        a = [f"n{i}" for i in rng.sample(range(20), rng.randint(1, 8))]
        b = [f"n{i}" for i in rng.sample(range(20), rng.randint(1, 8))]
        j = jaccard(a, b)
        assert 0.0 <= j <= 1.0
        assert abs(j - jaccard(b, a)) < 1e-12
    assert jaccard(["a", "b"], ["a", "b"]) == 1.0
    assert jaccard([], ["a"]) == 0.0


def test_k_routes_diversity_and_bound(rng):
    p = AlgoParams()
    for _ in range(30):
        g = build_index("s", rand_graph(rng, n=rng.randint(10, 30), density=3.0))
        ids = list(g.nodes)
        a, b = rng.choice(ids), rng.choice(ids)
        if a == b:
            continue
        routes = k_shortest_routes(g, a, b, lambda x: 0.5, p)
        if not routes:
            continue
        assert routes[0]["role"] == "primary"
        assert len(routes) <= p.k_routes
        best = routes[0]["cost"]
        bound = max(p.route_abs, p.route_ratio * best)
        for r in routes[1:]:
            assert r["cost"] <= bound + 1e-9
            assert jaccard(r["path"], routes[0]["path"]) < p.route_jaccard


# ---------- 教学链 ----------

@pytest.mark.asyncio
async def test_chain_invariants_random(tmp_path, rng):
    """核心不变量：无重复、不超长、硬先修必在前、结构完整。"""
    p = AlgoParams()
    for it in range(40):
        ann = _svc(Path(tempfile.mkdtemp()))
        payload = rand_graph(rng) if it % 2 else rand_chain_graph(rng)
        g = build_index(f"s{it}", payload)
        await rand_annotations(rng, ann, f"s{it}", [n["label"] for n in payload["nodes"]],
                               coverage=rng.uniform(0.2, 0.9))
        eng = RetrievalEngine(g, ann, p)
        mode = rng.choice(MODES)
        origin = rng.choice(list(g.nodes))
        r = await eng.search(origin, mode=mode, top_k=rng.randint(2, 12))
        assert "error" not in r, r
        ids = [l["node"]["id"] for l in r["chain"]]
        assert len(ids) == len(set(ids)), "链内不得重复"
        assert len(ids) <= p.max_chain
        pos = {x: i for i, x in enumerate(ids)}
        anc = g.hard_ancestors(list(g.nodes))   # 全图判环，避免截断导致误报
        for nid in ids:
            for pre, w in g.prereq_of.get(nid, []):
                if pre in pos and w >= 1.0:
                    if nid in anc.get(pre, set()) and pre in anc.get(nid, set()):
                        continue  # 同 SCC，环内顺序不可避免
                    assert pos[pre] < pos[nid], f"先修倒序 {pre}->{nid} mode={mode}"
        for i, link in enumerate(r["chain"]):
            assert link["step"] == i + 1
            assert isinstance(link["advice"], list)
            assert 0.0 <= link["readiness"] <= 1.0
            assert link["reason"] in ("scored", "prerequisite_gap", "origin")


@pytest.mark.asyncio
async def test_mode_origin_semantics(tmp_path, rng):
    """answer 含出发点（未掌握时），learn/survey 不含。"""
    for _ in range(20):
        ann = _svc(Path(tempfile.mkdtemp()))
        payload = rand_chain_graph(rng)
        g = build_index("s", payload)
        eng = RetrievalEngine(g, ann, AlgoParams())
        origin = rng.choice(list(g.nodes))
        for mode in MODES:
            r = await eng.search(origin, mode=mode, top_k=10)
            ids = [l["node"]["id"] for l in r["chain"]]
            if mode == "answer":
                assert origin in ids, f"answer 应含本体 {ids}"
            elif mode in ("learn", "survey"):
                assert origin not in ids, f"{mode} 不应含出发点"


@pytest.mark.asyncio
async def test_readiness_blocks_unlearnable_successors(tmp_path):
    """先修未学的后继不得排在先修之前（readiness×gain 的核心价值）。"""
    ann = _svc(Path(tempfile.mkdtemp()))
    nodes = [{"id": x, "label": L, "type": "concept", "summary": "",
              "sources": [{"chapter": 1, "chunk_id": "c1-1"}]}
             for x, L in (("p", "基础"), ("m", "中间"), ("q", "高阶"))]
    edges = [{"source": "p", "target": "m", "relation": "prerequisite", "weight": 1.0},
             {"source": "m", "target": "q", "relation": "prerequisite", "weight": 1.0}]
    g = build_index("s", {"nodes": nodes, "edges": edges})
    await ann.annotate("s", "基础", mastery=1.0)
    eng = RetrievalEngine(g, ann, AlgoParams())
    await eng.prime()   # 直接读 readiness_of 前必须加载标注表
    assert eng.readiness_of("m") > eng.readiness_of("q")
    r = await eng.search("p", mode="learn", top_k=5)
    ids = [l["node"]["id"] for l in r["chain"]]
    if "m" in ids and "q" in ids:
        assert ids.index("m") < ids.index("q")


@pytest.mark.asyncio
async def test_empty_and_degenerate_graphs(tmp_path, rng):
    ann = _svc(Path(tempfile.mkdtemp()))
    cases = [
        {"nodes": [{"id": "a", "label": "孤点", "type": "concept", "summary": "", "sources": []}], "edges": []},
        {"nodes": [{"id": "a", "label": "A", "type": "concept", "summary": "", "sources": [{"chapter": 1, "chunk_id": "c1-1"}]},
                   {"id": "b", "label": "B", "type": "concept", "summary": "", "sources": [{"chapter": 1, "chunk_id": "c1-1"}]}],
         "edges": []},
    ]
    for i, payload in enumerate(cases):
        g = build_index(f"d{i}", payload)
        eng = RetrievalEngine(g, ann, AlgoParams())
        for mode in MODES:
            r = await eng.search("a", mode=mode)
            assert "error" not in r
            assert isinstance(r["chain"], list)


@pytest.mark.asyncio
async def test_unknown_origin_and_mode(tmp_path, rng):
    ann = _svc(Path(tempfile.mkdtemp()))
    g = build_index("s", rand_graph(rng, n=5))
    eng = RetrievalEngine(g, ann, AlgoParams())
    assert "error" in await eng.search("不存在的点")
    assert "error" in await eng.search(list(g.nodes)[0], mode="bogus")


@pytest.mark.asyncio
async def test_filters_respected(tmp_path, rng):
    for _ in range(15):
        ann = _svc(Path(tempfile.mkdtemp()))
        payload = rand_graph(rng, n=rng.randint(15, 40), chapters=4)
        g = build_index("s", payload)
        eng = RetrievalEngine(g, ann, AlgoParams())
        origin = rng.choice(list(g.nodes))
        ch = rng.randint(1, 4)
        r = await eng.search(origin, mode="survey", filters={"chapters": [ch]})
        allowed = {n["id"] for n in payload["nodes"]
                   if any(s.get("chapter") == ch for s in n["sources"])} | {origin}
        for link in r["chain"]:
            # 闭包补入的先修可越界（可学性优先），其余必须在过滤集内
            if link["reason"] != "prerequisite_gap":
                assert link["node"]["id"] in allowed