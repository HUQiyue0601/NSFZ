"""第四轮审核发现的回归：换书竞态、目录缓存失效、建图失败上报、空图、null 字段。"""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import httpx
import pytest

from kgraph.contract import validate_graph, graph_content_hash
from kgraph.harness_client import HarnessClient, HarnessError
from kgraph.service import Service
from kgraph.storage import JsonStore

from conftest import rand_graph


# P2: 换书后目录缓存必须失效（书名不得长期停留旧书）
@pytest.mark.asyncio
async def test_toc_invalidated_on_graph_change(rng):
    from fastapi import FastAPI
    state = {"title": "book1", "id": "b1"}
    calls = {"n": 0}
    app = FastAPI()

    @app.get("/api/sessions/{sid}")
    async def sess(sid: str):
        calls["n"] += 1
        return {"id": sid, "book": {"id": state["id"], "title": state["title"], "format": "md"}}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        client = HarnessClient("http://t")
        client._client = c
        svc = Service(JsonStore(Path(tempfile.mkdtemp())), client)
        p1 = rand_graph(rng, n=4)
        await svc.accept_push("s1", p1)
        ch1 = await svc.list_chapters("s1")
        assert ch1["book"]["title"] == "book1"
        # 换书 + 新图
        state.update(title="book2", id="b2")
        p2 = rand_graph(rng, n=6)
        await svc.accept_push("s1", p2)
        ch2 = await svc.list_chapters("s1")
        assert ch2["book"]["title"] == "book2", f"目录缓存未失效: {ch2['book']}"
        await svc.aclose()


@pytest.mark.asyncio
async def test_empty_book_not_cached():
    from fastapi import FastAPI
    state = {"book": {}}
    app = FastAPI()

    @app.get("/api/sessions/{sid}")
    async def sess(sid: str):
        return {"id": sid, "book": state["book"]}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        client = HarnessClient("http://t")
        client._client = c
        assert await client.book_toc("s1") == {}
        state["book"] = {"id": "b1", "title": "后来有书了"}
        got = await client.book_toc("s1")
        assert got.get("title") == "后来有书了", f"空 book 被永久缓存: {got}"
        await client.aclose()


# P3: 已失败的建图不得报成"仍在进行"
@pytest.mark.asyncio
async def test_failed_build_reports_error_not_running():
    from fastapi import FastAPI
    app = FastAPI()

    @app.get("/api/sessions/{sid}/graph")
    async def graph(sid: str):
        return {"status": "running", "tasks": [{"id": "gb-1", "status": "running"}]}

    @app.get("/api/graph-build/{tid}")
    async def status(tid: str):
        return {"id": tid, "status": "error", "error": "模型鉴权失败"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        client = HarnessClient("http://t")
        client._client = c
        svc = Service(JsonStore(Path(tempfile.mkdtemp())), client)
        r = await svc.import_session("s1", wait_budget=5)
        assert r.get("error"), f"失败被当成运行中: {r}"
        assert "模型鉴权失败" in r["error"], r
        await svc.aclose()


@pytest.mark.asyncio
async def test_done_but_empty_graph_reports_error():
    from fastapi import FastAPI
    app = FastAPI()
    hits = {"build": 0}

    @app.get("/api/sessions/{sid}/graph")
    async def graph(sid: str):
        return {"status": "done", "nodes": [], "edges": []}

    @app.post("/api/sessions/{sid}/graph-build")
    async def build(sid: str, req: dict = {}):
        hits["build"] += 1
        return {"id": f"gb-{hits['build']}", "status": "running"}

    @app.get("/api/graph-build/{tid}")
    async def status(tid: str):
        return {"id": tid, "status": "done"}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        client = HarnessClient("http://t")
        client._client = c
        svc = Service(JsonStore(Path(tempfile.mkdtemp())), client)
        r = await svc.import_session("s1", wait_budget=5)
        assert r.get("error") and "图为空" in r["error"], r
        await svc.aclose()


# P7: null summary/evidence 不得变成字符串 "None"
def test_null_summary_evidence_become_empty(rng):
    payload = {"nodes": [{"id": "a", "label": "A", "summary": None},
                         {"id": "b", "label": "B"}],
               "edges": [{"source": "a", "target": "b", "relation": "relates",
                          "weight": 0.5, "evidence": None}]}
    nodes, edges = validate_graph(payload)
    assert nodes[0]["summary"] == "", nodes[0]["summary"]
    assert nodes[1]["summary"] == ""
    assert edges[0]["evidence"] == "", edges[0]["evidence"]
    # 指纹仍稳定
    assert graph_content_hash(nodes, edges) == graph_content_hash(nodes, edges)


# P6: 低分兜底文案计数只算兜底本身
@pytest.mark.asyncio
async def test_fallback_count_excludes_closure():
    from kgraph.annotations import AnnotationStore
    from kgraph.graph_index import build_index
    from kgraph.retrieval import RetrievalEngine
    from kgraph.config import AlgoParams
    ann = AnnotationStore(JsonStore(Path(tempfile.mkdtemp())))
    ns = [{"id": x, "label": x.upper(), "type": t, "summary": "",
           "sources": [{"chapter": 1, "chunk_id": "c1-1"}]}
          for x, t in (("s", "concept"), ("t", "concept"), ("u", "concept"), ("p", "method"))]
    es = [{"source": "s", "target": "t", "relation": "relates", "weight": 0.1},
          {"source": "s", "target": "u", "relation": "relates", "weight": 0.1},
          {"source": "p", "target": "t", "relation": "prerequisite", "weight": 1.0}]
    g = build_index("s", {"nodes": ns, "edges": es})
    eng = RetrievalEngine(g, ann, AlgoParams())
    r = await eng.search("s", mode="learn", top_k=5, filters={"node_types": ["concept"]})
    note = next((n for n in r["order_notes"] if "低于阈值" in n), "")
    assert note, r["order_notes"]
    gap = [l for l in r["chain"] if l["reason"] == "prerequisite_gap"]
    if gap:
        assert "另补入" in note, f"补入点未与兜底计数区分: {note}"