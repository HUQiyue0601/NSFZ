"""交叉验证：独立审查代理点名要求复核的 7 条断言。全随机样本。"""
from __future__ import annotations

import random
import tempfile
from pathlib import Path

import pytest

from kgraph.annotations import AnnotationStore
from kgraph.config import AlgoParams
from kgraph.graph_index import build_index
from kgraph.retrieval import RetrievalEngine, MODES
from kgraph.storage import JsonStore

from conftest import rand_graph, rand_chain_graph, rand_annotations


def _ann():
    return AnnotationStore(JsonStore(Path(tempfile.mkdtemp())))


# 1. answer 无条件含出发点（含已掌握、含低分被截断场景）
@pytest.mark.asyncio
async def test_answer_always_contains_origin(rng):
    p = AlgoParams()
    for it in range(60):
        ann = _ann()
        payload = rand_graph(rng, n=rng.randint(10, 45), density=rng.uniform(2.0, 5.0))
        g = build_index(f"s{it}", payload)
        labels = [n["label"] for n in payload["nodes"]]
        await rand_annotations(rng, ann, f"s{it}", labels, coverage=rng.uniform(0.3, 1.0))
        origin = rng.choice(list(g.nodes))
        # 一半概率把出发点标为已掌握，检验"无条件"
        if it % 2:
            await ann.annotate(f"s{it}", g.nodes[origin]["label"], mastery=1.0)
        r = await eng_search(g, ann, p, origin, "answer", top_k=rng.randint(1, 12))
        ids = [l["node"]["id"] for l in r["chain"]]
        assert origin in ids, f"answer 必须含本体 origin={origin} chain={ids}"


async def eng_search(g, ann, p, origin, mode, top_k=8, filters=None):
    eng = RetrievalEngine(g, ann, p)
    return await eng.search(origin, mode=mode, top_k=top_k, filters=filters)


# 2. review 模式 closure_added 必须为空
@pytest.mark.asyncio
async def test_review_never_adds_new_points(rng):
    p = AlgoParams()
    for it in range(50):
        ann = _ann()
        payload = rand_chain_graph(rng) if it % 2 else rand_graph(rng)
        g = build_index(f"s{it}", payload)
        await rand_annotations(rng, ann, f"s{it}", [n["label"] for n in payload["nodes"]],
                               coverage=rng.uniform(0.2, 0.9))
        origin = rng.choice(list(g.nodes))
        r = await eng_search(g, ann, p, origin, "review", top_k=rng.randint(2, 10))
        assert r["closure_added"] == [], f"review 不得补新点: {r['closure_added']}"
        assert not any(l["reason"] == "prerequisite_gap" for l in r["chain"])


# 3. deferred 三桶互不重叠且都不含已入链节点
@pytest.mark.asyncio
async def test_deferred_buckets_disjoint_from_chain(rng):
    p = AlgoParams()
    for it in range(60):
        ann = _ann()
        payload = rand_graph(rng, n=rng.randint(15, 50), density=rng.uniform(2.0, 5.0))
        g = build_index(f"s{it}", payload)
        await rand_annotations(rng, ann, f"s{it}", [n["label"] for n in payload["nodes"]],
                               coverage=rng.uniform(0.2, 1.0))
        origin = rng.choice(list(g.nodes))
        r = await eng_search(g, ann, p, origin, rng.choice(MODES), top_k=rng.randint(2, 12))
        chain_ids = {l["node"]["id"] for l in r["chain"]}
        d = r["deferred"]
        buckets = [{n["id"] for n in d[k]} for k in
                   ("below_threshold", "over_chain_limit", "closure_truncated")]
        for b in buckets:
            assert not (b & chain_ids), f"deferred 与链重叠: {b & chain_ids}"
        for i in range(len(buckets)):
            for j in range(i + 1, len(buckets)):
                assert not (buckets[i] & buckets[j]), \
                    f"deferred 桶间重叠: {buckets[i] & buckets[j]}"


# 4. 长链时 closure_truncated 应含全部深层缺口
@pytest.mark.asyncio
async def test_long_chain_reports_all_truncated_gaps(rng):
    p = AlgoParams()
    for _ in range(20):
        depth = p.max_closure + p.max_chain + rng.randint(5, 25)
        nodes = [{"id": f"c{i}", "label": f"深链{i}", "type": "concept", "summary": "",
                  "sources": [{"chapter": 1, "chunk_id": "c1-1"}]} for i in range(depth)]
        edges = [{"source": f"c{i}", "target": f"c{i+1}", "relation": "prerequisite", "weight": 1.0}
                 for i in range(depth - 1)]
        g = build_index("deep", {"nodes": nodes, "edges": edges})
        picked, trunc = g.prereq_closure([f"c{depth-1}"], lambda x: 0.0, limit=p.max_closure)
        assert len(picked) == p.max_closure
        # 全部未入选缺口都要报告，不能只报第一个
        expect = {f"c{i}" for i in range(depth - 1)} - set(picked)
        assert set(trunc) == expect, f"漏报 {len(expect - set(trunc))} 个深层缺口"


# 5. contains 与 prerequisite 方向相反时软重排不得制造倒序
@pytest.mark.asyncio
async def test_soft_reorder_opposing_directions(rng):
    p = AlgoParams()
    for it in range(50):
        ann = _ann()
        n = rng.randint(8, 25)
        nodes = [{"id": f"n{i}", "label": f"K{i}", "type": "concept", "summary": "",
                  "sources": [{"chapter": 1, "chunk_id": "c1-1"}]} for i in range(n)]
        edges = []
        for _ in range(int(n * 2.5)):
            a, b = rng.randrange(n), rng.randrange(n)
            if a == b:
                continue
            # 刻意制造 contains 与 prerequisite 反向
            if rng.random() < 0.5:
                edges.append({"source": f"n{a}", "target": f"n{b}",
                              "relation": "prerequisite", "weight": 1.0})
                edges.append({"source": f"n{b}", "target": f"n{a}",
                              "relation": "contains", "weight": 1.0})
            else:
                edges.append({"source": f"n{a}", "target": f"n{b}",
                              "relation": rng.choice(["contains", "applies", "similar"]),
                              "weight": rng.choice([0.5, 1.0])})
        g = build_index(f"s{it}", {"nodes": nodes, "edges": edges})
        eng = RetrievalEngine(g, ann, p)
        r = await eng.search(rng.choice(list(g.nodes)), mode=rng.choice(MODES), top_k=10)
        ids = [l["node"]["id"] for l in r["chain"]]
        pos = {x: i for i, x in enumerate(ids)}
        # 非环硬先修对必须正序。判环用**全图**祖先集：链被 max_chain 截断后，
        # 原本互为祖先的两点可能只剩单向可达，用链内祖先会把环内不可避免的
        # 倒序误判为缺陷。
        anc = g.hard_ancestors(list(g.nodes))
        for nid in ids:
            for pre, w in g.prereq_of.get(nid, []):
                if pre in pos and w >= 1.0:
                    if nid in anc.get(pre, set()) and pre in anc.get(nid, set()):
                        continue  # 同属强连通分量，环内顺序不可避免
                    assert pos[pre] < pos[nid], f"非环硬先修倒序 {pre}->{nid} chain={ids}"


# 6. 未 prime 应抛 RuntimeError
@pytest.mark.asyncio
async def test_unprimed_engine_fails_fast(rng):
    ann = _ann()
    g = build_index("s", rand_graph(rng, n=6))
    eng = RetrievalEngine(g, ann, AlgoParams())
    nid = list(g.nodes)[0]
    with pytest.raises(RuntimeError):
        eng.mastery_of(nid)
    with pytest.raises(RuntimeError):
        eng.readiness_of(nid)
    # 无先修节点走早返回分支，同样必须 fail-fast（否则静默返回 1.0）
    iso = build_index("iso", {"nodes": [{"id": "z", "label": "孤点", "type": "concept",
                                         "summary": "", "sources": []}], "edges": []})
    eng2 = RetrievalEngine(iso, _ann(), AlgoParams())
    with pytest.raises(RuntimeError):
        eng2.readiness_of("z")
    await eng.prime()
    assert 0.0 <= eng.mastery_of(nid) <= 1.0   # prime 后正常


# 7. session_id 含特殊字符时重启后数据独立
@pytest.mark.asyncio
async def test_session_id_collision_isolation(rng):
    tmp = Path(tempfile.mkdtemp())
    ids = ["s:1", "s.1", "s 1", "s_1", "s/1", "s\\1", "s?1", "s*1", "s|1", "s1"]
    payloads = {sid: rand_graph(rng, n=5 + i) for i, sid in enumerate(ids)}
    store = JsonStore(tmp)
    for sid, payload in payloads.items():
        ann = AnnotationStore(store)
        from kgraph.service import Service
        svc = Service(store)
        await svc.accept_push(sid, payload)
        await svc.annotations.annotate(sid, payload["nodes"][0]["label"], mastery=0.25)
    files = list(tmp.glob("*.json"))
    graph_files = [f for f in files if f.name.startswith("graph-")]
    assert len(graph_files) == len(ids), f"文件名碰撞：{len(graph_files)} != {len(ids)}"
    # 重启后逐一校验内容独立
    store2 = JsonStore(tmp)
    from kgraph.service import Service
    svc2 = Service(store2)
    for sid, payload in payloads.items():
        g = await svc2.load_local(sid)
        assert g is not None, sid
        assert len(g.nodes) == len(payload["nodes"]), f"{sid} 数据被覆盖"
        a = await svc2.annotations.peek(sid, payload["nodes"][0]["label"])
        assert a is not None and a.mastery == 0.25, sid
    # 删一个不误伤其他
    await svc2.drop(ids[0])
    for sid in ids[1:]:
        assert (await svc2.load_local(sid)) is not None, f"误删 {sid}"