"""REST 层测试：app.py 的全部端点。此前无任何 TestClient 覆盖。

用 httpx ASGITransport 离线跑，随机样本；不依赖 harness 在线。
"""
from __future__ import annotations

import random
import tempfile
from pathlib import Path

import httpx
import pytest

from kgraph.app import create_app
from kgraph.config import settings

from conftest import rand_graph


@pytest.fixture
async def client(rng):
    app = create_app(Path(tempfile.mkdtemp()))
    state = app.state.kg
    # 不自动连 WS（测试离线）
    await state.bridge.stop()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c, state
    await state.service.aclose()


async def _seed(c, state, rng, sid="s1", **kw):
    payload = rand_graph(rng, **kw)
    r = await c.put(f"/api/graphs/{sid}", json=payload)
    assert r.status_code == 200, r.text
    return payload


@pytest.mark.asyncio
async def test_health_and_tools(client, rng):
    c, _ = client
    r = await c.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and "tools" in body and "bridge" in body
    r2 = await c.get("/api/tools")
    assert r2.status_code == 200
    names = {t["name"] for t in r2.json()["tools"]}
    assert {"kg_help", "kg_import", "kg_retrieve", "kg_annotate"} <= names


@pytest.mark.asyncio
async def test_graph_lifecycle(client, rng):
    c, _ = client
    payload = await _seed(c, None, rng, n=8)
    r = await c.get("/api/graphs/s1")
    assert r.status_code == 200 and len(r.json()["nodes"]) == len(payload["nodes"])
    r2 = await c.delete("/api/graphs/s1")
    assert r2.json()["deleted"] is True
    assert (await c.get("/api/graphs/s1")).status_code == 404


@pytest.mark.asyncio
async def test_unimported_returns_404(client, rng):
    c, _ = client
    for path in ["/api/graphs/nope", "/api/sessions/nope/chapters",
                 "/api/sessions/nope/nodes", "/api/sessions/nope/nodes/x"]:
        assert (await c.get(path)).status_code == 404, path


@pytest.mark.asyncio
async def test_chapters_and_nodes_filters(client, rng):
    c, _ = client
    payload = await _seed(c, None, rng, n=20, chapters=4)
    ch = (await c.get("/api/sessions/s1/chapters")).json()
    assert ch["chapters"]
    target_ch = ch["chapters"][0]["chapter"]
    r = await c.get(f"/api/sessions/s1/nodes?chapter={target_ch}&limit=1000")
    assert r.status_code == 200
    for n in r.json()["nodes"]:
        assert target_ch in n["chapters"]
    # node_types 多值
    r2 = await c.get("/api/sessions/s1/nodes?node_types=concept&node_types=method&limit=1000")
    assert r2.status_code == 200
    for n in r2.json()["nodes"]:
        assert n["type"] in ("concept", "method")
    # 负 limit/offset 不得反向切片
    r3 = await c.get("/api/sessions/s1/nodes?limit=-5&offset=-3")
    assert r3.status_code == 200


@pytest.mark.asyncio
async def test_node_detail_label_with_slash(client, rng):
    """含 `/` 的 label 必须可达（接口文档承诺 ref 可为 label）。"""
    c, _ = client
    payload = {"nodes": [{"id": "n1", "label": "TCP/IP", "type": "concept",
                          "summary": "协议栈", "sources": [{"chapter": 1, "chunk_id": "c1-1"}]}],
               "edges": []}
    assert (await c.put("/api/graphs/slash", json=payload)).status_code == 200
    for ref in ["n1", "TCP/IP", "TCP%2FIP"]:
        r = await c.get(f"/api/sessions/slash/nodes/{ref}")
        assert r.status_code == 200, f"{ref} -> {r.status_code}"
        assert r.json()["id"] == "n1"


@pytest.mark.asyncio
async def test_annotate_single_and_bulk(client, rng):
    c, _ = client
    payload = await _seed(c, None, rng, n=6)
    lbl = payload["nodes"][0]["label"]
    r = await c.post("/api/annotate", json={"session_id": "s1", "node": lbl,
                                            "mastery": 0.75, "quality": 4})
    assert r.status_code == 200 and r.json()["mastery"] == 0.75
    r2 = await c.post("/api/annotate", json={"session_id": "s1", "items": [
        {"node": n["label"], "rarity": 0.9} for n in payload["nodes"][1:4]]})
    assert r2.status_code == 200 and r2.json()["updated"] == 3
    # 缺 node 与 items → 422
    r3 = await c.post("/api/annotate", json={"session_id": "s1"})
    assert r3.status_code == 422


@pytest.mark.asyncio
async def test_retrieve_all_modes(client, rng):
    c, _ = client
    payload = await _seed(c, None, rng, n=15)
    origin = payload["nodes"][0]["id"]
    for mode in ("learn", "review", "answer", "survey"):
        r = await c.post("/api/retrieve", json={"session_id": "s1", "origin": origin,
                                                "mode": mode, "top_k": 6})
        assert r.status_code == 200, r.text
        assert "chain" in r.json()
    bad = await c.post("/api/retrieve", json={"session_id": "s1", "origin": origin,
                                              "mode": "bogus"})
    assert bad.status_code == 422
    missing = await c.post("/api/retrieve", json={"session_id": "s1", "origin": "不存在"})
    assert missing.status_code == 422


@pytest.mark.asyncio
async def test_query_compat_endpoint(client, rng):
    c, _ = client
    payload = await _seed(c, None, rng, n=10)
    lbl = payload["nodes"][0]["label"]
    r = await c.post("/query", json={"session_id": "s1", "query": lbl, "top_k": 3})
    assert r.status_code == 200
    body = r.json()
    assert {"nodes", "edges", "snippets"} <= set(body)
    # 未入库返回空而非报错
    r2 = await c.post("/query", json={"session_id": "nope", "query": "x"})
    assert r2.status_code == 200 and r2.json()["nodes"] == []


@pytest.mark.asyncio
async def test_tool_debug_endpoint_prefixes(client, rng):
    c, _ = client
    for name in ("kg_help", "frontend_kg_help", "help"):
        r = await c.post(f"/api/tools/{name}", json={"topic": "quality"})
        assert r.status_code == 200 and "quality_scale" in r.json(), name


@pytest.mark.asyncio
async def test_push_invalid_graph_422(client, rng):
    c, _ = client
    for bad in [{"nodes": [], "edges": []},
                {"nodes": [{"id": None, "label": "A"}], "edges": []},
                {"nodes": [{"id": "a", "label": "A"}],
                 "edges": [{"source": "a", "target": "ghost", "relation": "relates"}]}]:
        r = await c.put("/api/graphs/bad", json=bad)
        assert r.status_code == 422, bad


@pytest.mark.asyncio
async def test_corrupt_store_degrades_not_500(client, rng):
    """落盘被改坏时端点应降级，不得 500。"""
    c, state = client
    await _seed(c, state, rng, n=5)
    # 标注文件顶层写成列表
    await state.store.save("annot-s1", ["broken"])
    state.service.annotations._cache.pop("s1", None)
    r = await c.get("/api/sessions/s1/nodes")
    assert r.status_code == 200, r.text
    r2 = await c.get("/api/sessions/s1/chapters")
    assert r2.status_code == 200, r2.text


@pytest.mark.asyncio
async def test_book_non_dict_no_500(client, rng):
    c, _ = client
    payload = {"book": "not-a-dict",
               "nodes": [{"id": "a", "label": "A", "type": "concept", "summary": "",
                          "sources": [{"chapter": 1, "chunk_id": "c1-1"}]}],
               "edges": []}
    assert (await c.put("/api/graphs/bk", json=payload)).status_code == 200
    assert (await c.get("/api/sessions/bk/chapters")).status_code == 200