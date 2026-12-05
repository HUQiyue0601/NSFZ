"""第三轮审核发现的回归测试。判据用**全图传递闭包**，不再只查直达边。"""
from __future__ import annotations

import asyncio
import random
import tempfile
from pathlib import Path

import httpx
import pytest

from kgraph.annotations import AnnotationStore
from kgraph.app import create_app
from kgraph.config import AlgoParams
from kgraph.dispatcher import Dispatcher
from kgraph.graph_index import build_index
from kgraph.harness_client import HarnessClient
from kgraph.retrieval import RetrievalEngine, MODES
from kgraph.service import Service
from kgraph.storage import JsonStore

from conftest import rand_graph


def _ann():
    return AnnotationStore(JsonStore(Path(tempfile.mkdtemp())))


def _chain(depth: int, prefix="c"):
    ns = [{"id": f"{prefix}{i}", "label": f"L{i}", "type": "concept", "summary": "",
           "sources": [{"chapter": 1, "chunk_id": "c1-1"}]} for i in range(depth)]
    es = [{"source": f"{prefix}{i}", "target": f"{prefix}{i+1}",
           "relation": "prerequisite", "weight": 1.0} for i in range(depth - 1)]
    return {"nodes": ns, "edges": es}


def _transitive_inversions(g, ids):
    """全图传递先修倒序（排除同 SCC）。这是比直达边更强的判据。"""
    anc = g.full_hard_ancestors()
    pos = {x: i for i, x in enumerate(ids)}
    return [(a, v) for v in ids for a in anc.get(v, ())
            if a in pos and a != v and pos[a] > pos[v]
            and v not in anc.get(a, ())]


# S1: 先修路径经过被截断的中间节点时，根基础不得排到后代之后
@pytest.mark.asyncio
async def test_transitive_order_with_truncated_middle():
    g = build_index("s", _chain(10))
    eng = RetrievalEngine(g, _ann(), AlgoParams())
    r = await eng.search("c6", mode="learn", top_k=2)
    ids = [l["node"]["id"] for l in r["chain"]]
    assert not _transitive_inversions(g, ids), f"传递倒序: {ids}"
    # c1 被 max_closure 截断，但 c0 仍须排在 c2..c5 之前
    if "c0" in ids and "c2" in ids:
        assert ids.index("c0") < ids.index("c2"), ids


@pytest.mark.asyncio
async def test_transitive_order_pure_chains(rng):
    """纯硬先修链是教科书典型形态，此前 120/200 例倒序。"""
    p = AlgoParams()
    for it in range(60):
        depth = rng.randint(8, 20)
        g = build_index(f"s{it}", _chain(depth))
        eng = RetrievalEngine(g, _ann(), p)
        origin = rng.choice(list(g.nodes))
        r = await eng.search(origin, mode=MODES[it % 4], top_k=rng.randint(1, 4))
        ids = [l["node"]["id"] for l in r["chain"]]
        assert not _transitive_inversions(g, ids), f"depth={depth} origin={origin} {ids}"


@pytest.mark.asyncio
async def test_transitive_order_dense_random(rng):
    p = AlgoParams()
    for it in range(80):
        payload = rand_graph(rng, n=rng.randint(5, 40), density=rng.uniform(1.0, 4.0))
        g = build_index(f"d{it}", payload)
        eng = RetrievalEngine(g, _ann(), p)
        r = await eng.search(rng.choice(list(g.nodes)), mode=MODES[it % 4],
                             top_k=rng.randint(2, 12))
        ids = [l["node"]["id"] for l in r["chain"]]
        assert not _transitive_inversions(g, ids), f"it={it} {ids}"


# S3: book_toc 对非 dict book 必须降级，不得 AttributeError → 500
@pytest.mark.asyncio
async def test_book_toc_non_dict_degrades():
    from fastapi import FastAPI
    app = FastAPI()

    @app.get("/api/sessions/{sid}")
    async def sess(sid: str):
        return {"id": sid, "book": "not-a-dict"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        client = HarnessClient("http://t")
        client._client = c
        book = await client.book_toc("s1")
        assert book == {}
        svc = Service(JsonStore(Path(tempfile.mkdtemp())), client)
        await svc.accept_push("s1", {"nodes": [{"id": "a", "label": "A", "type": "concept",
                                                "summary": "", "sources": []}], "edges": []})
        ch = await svc.list_chapters("s1")     # 不得抛
        assert ch["chapters"] == [] or isinstance(ch["chapters"], list)


# S7: 目录缓存必须真正省掉往返
@pytest.mark.asyncio
async def test_toc_cache_avoids_roundtrip():
    from fastapi import FastAPI
    calls = {"n": 0}
    app = FastAPI()

    @app.get("/api/sessions/{sid}")
    async def sess(sid: str):
        calls["n"] += 1
        return {"id": sid, "book": {"id": "b1", "title": "T", "format": "md"}}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        client = HarnessClient("http://t")
        client._client = c
        for _ in range(3):
            await client.book_toc("s1")
        assert calls["n"] == 1, f"缓存未生效，往返 {calls['n']} 次"
        client.invalidate_toc("s1")
        await client.book_toc("s1")
        assert calls["n"] == 2


# S4: 布尔字符串不得被当真值（force_build:"false" 会烧 LLM 额度）
@pytest.mark.asyncio
async def test_bool_string_params(rng):
    from test_service import FakeHarness
    from kgraph.contract import validate_graph
    payload = rand_graph(rng, n=6)
    nodes, edges = validate_graph(payload)
    fake = FakeHarness({**payload, "nodes": nodes, "edges": edges, "status": "done"})
    svc = Service(JsonStore(Path(tempfile.mkdtemp())), fake)
    d = Dispatcher(svc)
    await svc.import_session("s1")
    builds = fake.calls.get("start_build", 0)
    for word in ("false", "False", "0", "no", "off"):
        r = await d.call("kg_import", {"session_id": "s1", "force_build": word})
        assert "error" not in r, r
    assert fake.calls.get("start_build", 0) == builds, "force_build:'false' 不得触发建图"
    r = await d.call("kg_import", {"session_id": "s1", "force_build": "true"})
    assert fake.calls.get("start_build", 0) == builds + 1
    bad = await d.call("kg_import", {"session_id": "s1", "force_build": "maybe"})
    assert "error" in bad
    await svc.aclose()


@pytest.mark.asyncio
async def test_increment_review_string_false(rng):
    svc = Service(JsonStore(Path(tempfile.mkdtemp())))
    await svc.accept_push("s1", {"nodes": [{"id": "a", "label": "A", "type": "concept",
                                            "summary": "", "sources": []}], "edges": []})
    d = Dispatcher(svc)
    r = await d.call("kg_annotate", {"session_id": "s1", "node": "A",
                                     "increment_review": "false"})
    assert r["review_count"] == 0, r
    r2 = await d.call("kg_annotate", {"session_id": "s1", "items": [
        {"node": "A", "increment_review": "false"}]})
    assert r2["results"][0]["review_count"] == 0
    await svc.aclose()


# S5: wait_budget=0 表示不等，不得退回 600s
@pytest.mark.asyncio
async def test_wait_budget_zero_means_no_wait():
    client = HarnessClient("http://127.0.0.1:1", timeout=1.0)
    from kgraph.harness_client import HarnessError
    with pytest.raises(HarnessError):
        await client.wait_build("gb-x", timeout=0)
    await client.aclose()


# S6: 含 %XX 字面量的 label 必须可达（不得二次解码）
@pytest.mark.asyncio
async def test_percent_literal_label_reachable():
    app = create_app(Path(tempfile.mkdtemp()))
    state = app.state.kg
    await state.bridge.stop()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        payload = {"nodes": [{"id": "n1", "label": "A%2FB", "type": "concept",
                              "summary": "", "sources": []},
                             {"id": "n2", "label": "TCP/IP", "type": "concept",
                              "summary": "", "sources": []}], "edges": []}
        assert (await c.put("/api/graphs/p", json=payload)).status_code == 200
        # 字面量 %2F 需按 %25 编码传输，服务端只解码一次得到 "A%2FB"
        r = await c.get("/api/sessions/p/nodes/A%252FB")
        assert r.status_code == 200, r.text
        assert r.json()["label"] == "A%2FB"
        # 含真实斜杠的 label 仍可达
        r2 = await c.get("/api/sessions/p/nodes/TCP/IP")
        assert r2.status_code == 200 and r2.json()["id"] == "n2"
    await state.service.aclose()


# T1/T2: 上轮修复缺回归测试
@pytest.mark.asyncio
async def test_updated_at_inf_clamped_and_serializable():
    """落盘被外部写成 inf（绕过 save 的 allow_nan=False）时，读回须钳到有限值，
    否则后续 annotate 落盘会因 inf 抛 ValueError → 500。"""
    import json
    tmp = Path(tempfile.mkdtemp())
    st = JsonStore(tmp)
    # 直接写文件模拟外部污染（JsonStore.save 本身正确拒绝 inf）
    (st.root / "annot-s1.json").write_text(
        json.dumps({"a": {"mastery": 0.5, "updated_at": float("inf")}}), encoding="utf-8")
    ann = AnnotationStore(st)
    table = await ann.load("s1")
    assert table["a"].updated_at < float("inf")
    await ann.annotate("s1", "a", mastery=0.75)   # 落盘不得因 inf 抛错


@pytest.mark.asyncio
async def test_quality_and_increment_counted_once():
    svc = Service(JsonStore(Path(tempfile.mkdtemp())))
    await svc.accept_push("s1", {"nodes": [{"id": "a", "label": "A", "type": "concept",
                                            "summary": "", "sources": []}], "edges": []})
    r = await svc.annotate("s1", "a", quality=5, increment_review=True)
    assert r["review_count"] == 1, r
    r2 = await svc.annotate("s1", "a", quality=2, increment_review=True)
    assert r2["review_count"] == 2 and r2["reps"] == 0, r2
    await svc.aclose()


# T5: 跨仓 relation 别名表必须逐项相等（原断言近似恒真）
def test_relation_alias_tables_equal():
    import sys
    here = Path(__file__).resolve().parent.parent
    for cand in (here.parent / "fz-ctx-manager-repository",
                 here.parent / "NSFZ" / "fz-ctx-manager-repository"):
        gb = cand / "src" / "fz_ctx_manager" / "graph_builder.py"
        if gb.exists():
            import importlib.util, types
            pkg = "_h_pkg3"
            if pkg not in sys.modules:
                m = types.ModuleType(pkg); m.__path__ = [str(gb.parent)]
                sys.modules[pkg] = m
                for sub, attr in (("models", "ModelRegistry"), ("sessions", "SessionManager")):
                    sm = types.ModuleType(f"{pkg}.{sub}")
                    setattr(sm, attr, type(attr, (), {}))
                    sys.modules[f"{pkg}.{sub}"] = sm
                    setattr(m, sub, sm)
            spec = importlib.util.spec_from_file_location(f"{pkg}.graph_builder", gb)
            mod = importlib.util.module_from_spec(spec)
            sys.modules[f"{pkg}.graph_builder"] = mod
            spec.loader.exec_module(mod)
            from kgraph.contract import RELATION_ALIASES, RELATION_WEIGHTS
            assert dict(mod._RELATION_ALIASES) == dict(RELATION_ALIASES)
            assert dict(mod.RELATION_WEIGHTS) == dict(RELATION_WEIGHTS)
            return
    pytest.skip("harness 仓库不可用")