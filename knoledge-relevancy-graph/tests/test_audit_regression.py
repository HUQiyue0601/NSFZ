"""审计发现问题的回归测试。全随机/对抗样本，不用专用固定样本。"""
from __future__ import annotations

import asyncio
import random
import tempfile
from pathlib import Path

import pytest

from kgraph.annotations import AnnotationStore
from kgraph.config import AlgoParams
from kgraph.dispatcher import Dispatcher
from kgraph.graph_index import build_index
from kgraph.retrieval import RetrievalEngine, MODES
from kgraph.service import Service
from kgraph.storage import JsonStore

from conftest import rand_graph, rand_annotations


def _ann():
    return AnnotationStore(JsonStore(Path(tempfile.mkdtemp())))


# S1: 大先修环不得清空链
@pytest.mark.asyncio
async def test_large_cycle_does_not_empty_chain(rng):
    p = AlgoParams()
    for n in [8, 10, 11, 12, 15, 20, 30]:
        nodes = [{"id": f"c{i}", "label": f"环{i}", "type": "concept", "summary": "",
                  "sources": [{"chapter": 1, "chunk_id": "c1-1"}]} for i in range(n)]
        edges = [{"source": f"c{i}", "target": f"c{(i+1)%n}",
                  "relation": "prerequisite", "weight": 1.0} for i in range(n)]
        g = build_index("s", {"nodes": nodes, "edges": edges})
        eng = RetrievalEngine(g, _ann(), p)
        for mode in MODES:
            r = await eng.search("c0", mode=mode, top_k=12)
            assert r["chain"], f"{n} 节点环 mode={mode} 返回空链"
            assert len(r["chain"]) <= p.max_chain


@pytest.mark.asyncio
async def test_mixed_cycle_and_chain_nonempty(rng):
    """环 + 挂在环上的长链，随机规模，链不得为空。"""
    p = AlgoParams()
    for _ in range(30):
        cyc = rng.randint(3, 15)
        tail = rng.randint(0, 12)
        n = cyc + tail
        nodes = [{"id": f"n{i}", "label": f"K{i}", "type": "concept", "summary": "",
                  "sources": [{"chapter": 1, "chunk_id": "c1-1"}]} for i in range(n)]
        edges = [{"source": f"n{i}", "target": f"n{(i+1)%cyc}",
                  "relation": "prerequisite", "weight": 1.0} for i in range(cyc)]
        for i in range(cyc, n):
            edges.append({"source": f"n{i-1}", "target": f"n{i}",
                          "relation": "prerequisite", "weight": 1.0})
        g = build_index("s", {"nodes": nodes, "edges": edges})
        eng = RetrievalEngine(g, _ann(), p)
        r = await eng.search(rng.choice(list(g.nodes)), mode=rng.choice(MODES), top_k=12)
        assert r["chain"], f"cyc={cyc} tail={tail} 空链"


# S9: 文件名单射（含转义标记自身碰撞）
def test_filename_injectivity_adversarial():
    st = JsonStore(Path(tempfile.mkdtemp()))
    names = ["s:1", "s_3a_1", "s.1", "s 1", "s_1", "s/1", "s\\1", "s?1", "s*1",
             "s|1", "s1", "s_2e_1", "s__1", "s-1", "会话:甲", "会话_3a_甲",
             # 大小写变体：Windows/macOS 文件系统大小写不敏感
             "S1", "graph-A", "graph-a", "Graph-A", "ABC", "abc"]
    # 用 casefold 比较：Path 在 Windows 上本就大小写不敏感，直接比会漏判
    keys = [st._path(n).name.casefold() for n in names]
    assert len(set(keys)) == len(names), "文件名必须单射（含大小写折叠）"


def test_filename_injectivity_random(rng):
    st = JsonStore(Path(tempfile.mkdtemp()))
    alphabet = "abZ019:-_. /\\?*|会话知识ABcD"
    names = set()
    while len(names) < 200:
        names.add("".join(rng.choice(alphabet) for _ in range(rng.randint(1, 12))))
    names = list(names)
    keys = [st._path(n).name.casefold() for n in names]
    assert len(set(keys)) == len(names)


def test_filename_injectivity_long_names():
    """超长名截断域必须与未截断域(≤120)不相交，否则可构造短名撞截断结果。"""
    import hashlib
    st = JsonStore(Path(tempfile.mkdtemp()))
    # 构造审计给出的反例形态：长名截断结果 vs 恰好等长的短名
    sid_x = "É" * 23 + "ab" + "c" * 21
    long_safe = st._path("graph-" + sid_x).name[:-5]
    sid_y = "É" * 23 + "ab-" + hashlib.sha256(("graph-" + sid_x).encode()).hexdigest()[:16]
    assert st._path("graph-" + sid_x).name != st._path("graph-" + sid_y).name, "长名截断碰撞"
    # 截断结果长度必须 >120
    assert len(long_safe) > 120, f"截断域与未截断域相交: {len(long_safe)}"
    # 大批长名随机互不碰撞
    names = ["x" * 200 + str(i) for i in range(50)] + ["É" * 60 + str(i) for i in range(50)]
    keys = [st._path(n).name.casefold() for n in names]
    assert len(set(keys)) == len(names)


@pytest.mark.asyncio
async def test_nonfinite_page_and_bad_chunk_id_normalized():
    """page=NaN/inf 与 chunk_id=dict/list 属脏输入，须归一而非 500。"""
    from kgraph.contract import validate_graph
    payload = {"nodes": [{"id": "a", "label": "A", "type": "concept", "summary": "",
                          "sources": [{"chapter": 1, "chunk_id": "c1-1", "page": float("nan")},
                                      {"chapter": 1, "chunk_id": {"bad": 1}},
                                      {"chapter": 2, "chunk_id": ["x"], "page": float("inf")},
                                      {"chapter": 3, "chunk_id": "c3-1", "page": 7},
                                      {"chapter": 4, "chunk_id": "c4-1", "page": 10 ** 400}]}],
               "edges": []}
    nodes, _ = validate_graph(payload)
    srcs = nodes[0]["sources"]
    assert all("page" not in s or isinstance(s["page"], (int, float)) for s in srcs)
    assert all(s["chunk_id"] is None or isinstance(s["chunk_id"], str) for s in srcs)
    assert any(s.get("page") == 7 for s in srcs), "合法 page 应保留"
    # 落盘不得因 NaN 抛错
    svc = Service(JsonStore(Path(tempfile.mkdtemp())))
    r = await svc.accept_push("s1", payload)
    assert r.get("imported"), r
    q = await svc.query_compat("s1", "A")
    assert isinstance(q.get("snippets"), list)
    await svc.aclose()


@pytest.mark.asyncio
async def test_case_differing_sessions_isolated():
    """仅大小写不同的 session_id 不得共用落盘文件（跨会话覆盖/误删）。"""
    from kgraph.service import Service
    tmp = Path(tempfile.mkdtemp())
    svc = Service(JsonStore(tmp))
    p_upper = {"nodes": [{"id": f"u{i}", "label": f"U{i}", "type": "concept",
                          "summary": "", "sources": []} for i in range(2)], "edges": []}
    p_lower = {"nodes": [{"id": f"l{i}", "label": f"L{i}", "type": "concept",
                          "summary": "", "sources": []} for i in range(3)], "edges": []}
    await svc.accept_push("S1", p_upper)
    await svc.accept_push("s1", p_lower)
    await svc.aclose()
    svc2 = Service(JsonStore(tmp))
    gu = await svc2.load_local("S1")
    gl = await svc2.load_local("s1")
    assert gu is not None and gl is not None
    assert len(gu.nodes) == 2 and len(gl.nodes) == 3, "跨会话覆盖"
    await svc2.drop("S1")
    assert await svc2.load_local("s1") is not None, "跨会话误删"
    await svc2.aclose()


# S4: book 非 dict 不得让下游崩
@pytest.mark.asyncio
async def test_book_non_dict_degrades(rng):
    for bad in ["字符串", 123, None, [], True]:
        svc = Service(JsonStore(Path(tempfile.mkdtemp())))
        payload = {"book": bad, "nodes": [{"id": "a", "label": "A", "type": "concept",
                                           "summary": "", "sources": [{"chapter": 1, "chunk_id": "c1-1"}]}],
                   "edges": []}
        r = await svc.accept_push("sX", payload)
        assert r.get("imported"), r
        ch = await svc.list_chapters("sX")   # 不得抛 TypeError
        assert ch["chapters"]
        await svc.aclose()


# S2: filters 必须约束 alternate_routes
@pytest.mark.asyncio
async def test_filters_constrain_alternate_routes(rng):
    for _ in range(25):
        payload = rand_graph(rng, n=rng.randint(12, 30), density=3.5)
        g = build_index("s", payload)
        eng = RetrievalEngine(g, _ann(), AlgoParams())
        origin = rng.choice(list(g.nodes))
        r = await eng.search(origin, mode="survey", top_k=8,
                             filters={"node_types": ["concept"]})
        allowed = {n["id"] for n in payload["nodes"] if n["type"] == "concept"} | {origin}
        for link in r["chain"]:
            for alt in link["alternate_routes"]:
                for nid in alt["path"]:
                    assert nid in allowed, f"备选路线越过滤界: {nid}"


# S3: review 模式文案不得对未安排复习的点说"已到复习期"
@pytest.mark.asyncio
async def test_review_wording_for_unscheduled(rng):
    payload = rand_graph(rng, n=10)
    g = build_index("s", payload)
    eng = RetrievalEngine(g, _ann(), AlgoParams())   # 全新图，无任何标注
    r = await eng.search(rng.choice(list(g.nodes)), mode="review", top_k=8)
    for link in r["chain"]:
        for adv in link["advice"]:
            if adv["type"] == "retrieval_practice":
                assert "已到复习期" not in adv["text"], "未安排复习不得声称已到期"


# S10: future_entry 阈值与全局未掌握阈值一致
@pytest.mark.asyncio
async def test_future_entry_single_missing_prereq():
    ann = _ann()
    nodes = [{"id": x, "label": L, "type": "concept", "summary": "",
              "sources": [{"chapter": 1, "chunk_id": "c1-1"}]}
             for x, L in (("p", "基础"), ("m", "中间"), ("q", "高阶"))]
    edges = [{"source": "p", "target": "m", "relation": "prerequisite", "weight": 1.0},
             {"source": "m", "target": "q", "relation": "prerequisite", "weight": 1.0}]
    g = build_index("s", {"nodes": nodes, "edges": edges})
    # m 只缺 p 这一个硬先修 → readiness = 0.7*0.5 + 0.3*0.5 = 0.5，
    # 旧判据 readiness<0.5 恰好漏掉它；新判据按 mastery<0.75 应给出 future_entry。
    eng = RetrievalEngine(g, ann, AlgoParams())
    r = await eng.search("q", mode="answer", top_k=6)
    link = next((l for l in r["chain"] if l["node"]["id"] == "m"), None)
    assert link is not None
    assert link["readiness"] == 0.5
    assert link["future_entry"] is not None, "缺单个先修（readiness=0.5）也应给 future_entry"
    assert link["future_entry"]["entry"]["id"] == "p"


# S5: 低分兜底必须显式告知（构造必然全低分的场景，断言不得恒真）
@pytest.mark.asyncio
async def test_below_floor_fallback_is_disclosed():
    p = AlgoParams()
    # 出发点与目标只有一条极弱 relates(0.1) 相连：affinity 极低，全部候选低于阈值。
    nodes = [{"id": x, "label": x.upper(), "type": "concept", "summary": "",
              "sources": [{"chapter": 1, "chunk_id": "c1-1"}]} for x in ("s", "t", "u")]
    edges = [{"source": "s", "target": "t", "relation": "relates", "weight": 0.1},
             {"source": "s", "target": "u", "relation": "relates", "weight": 0.1}]
    g = build_index("s", {"nodes": nodes, "edges": edges})
    eng = RetrievalEngine(g, _ann(), p)
    r = await eng.search("s", mode="learn", top_k=5)
    scores = [l["score"] for l in r["chain"] if l["reason"] == "scored"]
    assert scores and max(scores) < p.score_floor, f"本用例应全部低分: {scores}"
    assert r["chain"], "兜底不得返回空链"
    assert any("低于阈值" in n for n in r["order_notes"]), \
        f"降级必须显式告知: {r['order_notes']}"


# S6: 工具参数强转
@pytest.mark.asyncio
async def test_dispatcher_param_coercion(rng):
    payload = rand_graph(rng, n=12, chapters=3)
    svc = Service(JsonStore(Path(tempfile.mkdtemp())))
    await svc.accept_push("s1", payload)
    d = Dispatcher(svc)
    # 字符串数字应被接受
    r1 = await d.call("kg_list_nodes", {"session_id": "s1", "chapter": "1"})
    r2 = await d.call("kg_list_nodes", {"session_id": "s1", "chapter": 1})
    assert r1["total"] == r2["total"]
    r3 = await d.call("kg_list_nodes", {"session_id": "s1", "mastery_max": "0.5"})
    assert "error" not in r3
    # 非法值明确报错
    for bad in [{"chapter": "abc"}, {"mastery_max": "xyz"}, {"limit": "many"}]:
        r = await d.call("kg_list_nodes", {"session_id": "s1", **bad})
        assert "error" in r, bad
    await svc.aclose()


# S7: 并发 import 不重复建图
@pytest.mark.asyncio
async def test_concurrent_import_no_duplicate_build(rng):
    from test_service import FakeHarness
    from kgraph.contract import validate_graph
    payload = rand_graph(rng, n=10)
    nodes, edges = validate_graph(payload)
    fake = FakeHarness({**payload, "nodes": nodes, "edges": edges, "status": "done"})
    svc = Service(JsonStore(Path(tempfile.mkdtemp())), fake)
    results = await asyncio.gather(*[svc.import_session("s1") for _ in range(6)])
    assert all(r["imported"] for r in results)
    assert fake.calls.get("start_build", 0) == 0, "已有图时并发也不得建图"
    await svc.aclose()


# 长链 answer 本体必留（§11.1 方案 A）
@pytest.mark.asyncio
async def test_answer_origin_kept_long_chain():
    for depth in [11, 12, 15, 20, 30, 50]:
        nodes = [{"id": f"c{i}", "label": f"链{i}", "type": "concept", "summary": "",
                  "sources": [{"chapter": 1, "chunk_id": "c1-1"}]} for i in range(depth)]
        edges = [{"source": f"c{i}", "target": f"c{i+1}",
                  "relation": "prerequisite", "weight": 1.0} for i in range(depth - 1)]
        g = build_index("s", {"nodes": nodes, "edges": edges})
        eng = RetrievalEngine(g, _ann(), AlgoParams())
        origin = f"c{depth-1}"
        r = await eng.search(origin, mode="answer", top_k=20)
        ids = [l["node"]["id"] for l in r["chain"]]
        assert origin in ids, f"depth={depth} 本体丢失"
        assert len(ids) <= AlgoParams().max_chain