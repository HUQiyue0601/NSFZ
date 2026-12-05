"""harness 对接集成测试：真实 HTTP 往返（离线替身服务端），随机样本。

不依赖真实模型：用最小 FastAPI 替身实现 harness 的图相关路由，
验证本程序客户端的幂等、防回环、错误包装、原文取回等行为。
"""
from __future__ import annotations

import asyncio
import random
import tempfile
import threading
import time
from pathlib import Path

import pytest
import uvicorn
from fastapi import Body, FastAPI, HTTPException

from kgraph.contract import graph_content_hash, validate_graph
from kgraph.harness_client import HarnessClient, HarnessError
from kgraph.service import Service
from kgraph.storage import JsonStore

from conftest import rand_graph


def _fake_harness_app(state: dict) -> FastAPI:
    app = FastAPI()

    @app.get("/api/health")
    async def health():
        return {"ok": True}

    @app.get("/api/sessions/{sid}")
    async def session(sid: str):
        if sid not in state["sessions"]:
            raise HTTPException(404, "会话不存在")
        return {"id": sid, "book": state["book"]}

    @app.get("/api/sessions/{sid}/graph")
    async def get_graph(sid: str):
        g = state["graphs"].get(sid)
        if g is None:
            return {"status": "none", "tasks": []}
        return g

    @app.put("/api/sessions/{sid}/graph")
    async def put_graph(sid: str, payload: dict = Body(...)):
        try:
            nodes, edges = validate_graph(payload)
        except ValueError as e:
            raise HTTPException(422, str(e))
        h = graph_content_hash(nodes, edges)
        state["graphs"][sid] = {**payload, "nodes": nodes, "edges": edges,
                                "status": "done", "origin": "external", "content_hash": h}
        state["puts"] += 1
        return {"ok": True, "origin": "external", "content_hash": h,
                "nodes": len(nodes), "edges": len(edges)}

    @app.post("/api/sessions/{sid}/graph-build")
    async def build(sid: str, req: dict = Body(default_factory=dict)):
        state["builds"] += 1
        # 立即"完成"，把预置图放上去
        if state.get("seed_graph"):
            nodes, edges = validate_graph(state["seed_graph"])
            state["graphs"][sid] = {**state["seed_graph"], "nodes": nodes, "edges": edges,
                                    "status": "done"}
        return {"id": f"gb-{state['builds']}", "status": "running"}

    @app.get("/api/graph-build/{tid}")
    async def build_status(tid: str):
        return {"id": tid, "status": "done"}

    @app.get("/api/sessions/{sid}/book/chunks/{cid}")
    async def chunk(sid: str, cid: str):
        if cid not in state["chunks"]:
            raise HTTPException(404, "片段不存在")
        return state["chunks"][cid]

    return app


class _Server:
    def __init__(self, state):
        self.state = state
        cfg = uvicorn.Config(_fake_harness_app(state), host="127.0.0.1", port=0,
                             log_level="error", lifespan="off")
        self.server = uvicorn.Server(cfg)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self):
        self.thread.start()
        for _ in range(200):
            if self.server.started and self.server.servers:
                sock = self.server.servers[0].sockets[0]
                self.port = sock.getsockname()[1]
                return f"http://127.0.0.1:{self.port}"
            time.sleep(0.05)
        raise RuntimeError("替身服务端启动超时")

    def stop(self):
        self.server.should_exit = True
        self.thread.join(timeout=10)


@pytest.fixture
def harness_server(rng):
    state = {"sessions": {"s1": True}, "graphs": {}, "chunks": {},
             "builds": 0, "puts": 0, "seed_graph": None,
             "book": {"id": "b1", "title": "随机书", "format": "md"}}
    srv = _Server(state)
    url = srv.start()
    yield url, state
    srv.stop()


@pytest.mark.asyncio
async def test_real_http_import_idempotent(harness_server, rng):
    url, state = harness_server
    payload = rand_graph(rng, n=rng.randint(8, 25))
    nodes, edges = validate_graph(payload)
    state["graphs"]["s1"] = {**payload, "nodes": nodes, "edges": edges, "status": "done"}
    svc = Service(JsonStore(Path(tempfile.mkdtemp())), HarnessClient(url))
    r1 = await svc.import_session("s1")
    assert r1["imported"] and r1["source"] == "existing", r1
    builds = state["builds"]
    for _ in range(4):
        await svc.import_session("s1")
    assert state["builds"] == builds, "幂等：不得重复触发建图"
    await svc.aclose()


@pytest.mark.asyncio
async def test_real_http_loop_prevention(harness_server, rng):
    url, state = harness_server
    payload = rand_graph(rng, n=12)
    nodes, edges = validate_graph(payload)
    state["graphs"]["s1"] = {**payload, "nodes": nodes, "edges": edges, "status": "done"}
    svc = Service(JsonStore(Path(tempfile.mkdtemp())), HarnessClient(url))
    r1 = await svc.import_session("s1", push_back=True)
    assert r1["pushed"]["ok"]
    puts = state["puts"]
    r2 = await svc.import_session("s1", push_back=True)
    assert r2["skipped_push_reason"] == "already_ours"
    assert state["puts"] == puts, "拉回自己产物不应再 PUT"
    await svc.aclose()


@pytest.mark.asyncio
async def test_real_http_build_when_absent(harness_server, rng):
    url, state = harness_server
    state["seed_graph"] = rand_graph(rng, n=10)
    svc = Service(JsonStore(Path(tempfile.mkdtemp())), HarnessClient(url))
    r = await svc.import_session("s1")
    assert r["imported"] and state["builds"] == 1, r
    await svc.aclose()


@pytest.mark.asyncio
async def test_real_http_error_wrapping(harness_server, rng):
    url, state = harness_server
    client = HarnessClient(url)
    with pytest.raises(HarnessError):
        await client.get_chunk("s1", "不存在的片段")
    with pytest.raises(HarnessError):
        await client.get_session("nope")
    await client.aclose()
    # 完全不可达的地址也必须包装成 HarnessError
    dead = HarnessClient("http://127.0.0.1:1", timeout=2.0)
    with pytest.raises(HarnessError):
        await dead.health()
    await dead.aclose()


@pytest.mark.asyncio
async def test_real_http_snippets(harness_server, rng):
    url, state = harness_server
    payload = rand_graph(rng, n=8)
    nodes, edges = validate_graph(payload)
    state["graphs"]["s1"] = {**payload, "nodes": nodes, "edges": edges, "status": "done"}
    target = nodes[0]
    cid = target["sources"][0]["chunk_id"]
    state["chunks"][cid] = {"chunk_id": cid, "chapter": target["sources"][0]["chapter"],
                            "page": 3, "text": f"开头……{target['label']}……详细解释"}
    svc = Service(JsonStore(Path(tempfile.mkdtemp())), HarnessClient(url))
    await svc.import_session("s1")
    r = await svc.query_compat("s1", target["label"], top_k=3)
    assert r["nodes"]
    assert any(s["chunk_id"] == cid for s in r["snippets"]), r
    await svc.aclose()


@pytest.mark.asyncio
async def test_real_http_toc_cache(harness_server, rng):
    url, state = harness_server
    payload = rand_graph(rng, n=6)
    nodes, edges = validate_graph(payload)
    state["graphs"]["s1"] = {**payload, "nodes": nodes, "edges": edges, "status": "done"}
    svc = Service(JsonStore(Path(tempfile.mkdtemp())), HarnessClient(url))
    await svc.import_session("s1")
    b1 = await svc.harness.book_toc("s1")
    b2 = await svc.harness.book_toc("s1")
    assert b1 == b2 and b1["id"] == "b1"
    await svc.aclose()