"""第五轮审核发现的回归：延迟 PUT、首书作废、书身份缓存、批量非法值、drop 并发。"""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

import httpx
import pytest

from kgraph.annotations import AnnotationStore
from kgraph.service import Service
from kgraph.storage import JsonStore

from conftest import rand_graph


# 边2：图内容相同但书身份变了，目录缓存仍须失效
@pytest.mark.asyncio
async def test_toc_invalidated_on_book_identity_change(rng):
    from fastapi import FastAPI
    state = {"title": "Book One", "id": "b1"}
    app = FastAPI()

    @app.get("/api/sessions/{sid}")
    async def sess(sid: str):
        return {"id": sid, "book": {"id": state["id"], "title": state["title"], "format": "md"}}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        client = type("C", (), {})()
        from kgraph.harness_client import HarnessClient
        client = HarnessClient("http://t")
        client._client = c
        svc = Service(JsonStore(Path(tempfile.mkdtemp())), client)
        payload = rand_graph(rng, n=5)
        # 同一 nodes/edges，只换 book 元信息 → content_hash 不变
        p1 = {**payload, "book": {"book_id": "b1", "title": "Book One"}}
        await svc.accept_push("s1", p1)
        assert (await svc.list_chapters("s1"))["book"]["title"] == "Book One"
        state.update(title="Book Two", id="b2")
        p2 = {**payload, "book": {"book_id": "b2", "title": "Book Two"}}
        await svc.accept_push("s1", p2)
        got = (await svc.list_chapters("s1"))["book"]
        assert got["title"] == "Book Two", f"书身份变化未失效缓存: {got}"
        await svc.aclose()


# 边3：批量标注非法值不得清空已有标注
@pytest.mark.asyncio
async def test_bulk_invalid_value_keeps_existing():
    svc = Service(JsonStore(Path(tempfile.mkdtemp())))
    await svc.accept_push("s1", {"nodes": [{"id": "a", "label": "A", "type": "concept",
                                            "summary": "", "sources": []}], "edges": []})
    await svc.annotate("s1", "a", mastery=0.75, rarity=0.9)
    r = await svc.annotate_bulk("s1", [{"node": "A", "mastery": "abc", "rarity": "xyz"}])
    got = r["results"][0]
    assert got["mastery"] == 0.75, f"非法值清空了 mastery: {got}"
    assert got["rarity"] == 0.9, f"非法值清空了 rarity: {got}"
    await svc.aclose()


# 边5：drop 与 import 并发不得让图复活
@pytest.mark.asyncio
async def test_drop_and_import_do_not_resurrect(rng):
    from test_service import FakeHarness
    from kgraph.contract import validate_graph
    payload = rand_graph(rng, n=6)
    nodes, edges = validate_graph(payload)
    fake = FakeHarness({**payload, "nodes": nodes, "edges": edges, "status": "done"})
    svc = Service(JsonStore(Path(tempfile.mkdtemp())), fake)
    await svc.import_session("s1")
    # 并发 drop 与 import：无论顺序，最终状态必须自洽
    await asyncio.gather(svc.drop("s1"), svc.import_session("s1"))
    local = await svc.load_local("s1")
    in_mem = "s1" in svc.graphs
    # 要么都在（import 后到），要么都不在（drop 后到）；不得内存有而磁盘无
    assert bool(local) == in_mem, f"状态不一致: local={bool(local)} mem={in_mem}"
    await svc.aclose()


# 新边：fetch 后换书，不得把旧书图装进本地缓存还报 imported:true
@pytest.mark.asyncio
async def test_stale_book_not_cached_on_import(rng):
    from kgraph.harness_client import HarnessClient
    from kgraph.contract import validate_graph

    payload = rand_graph(rng, n=5)
    nodes, edges = validate_graph(payload)
    graph = {**payload, "nodes": nodes, "edges": edges, "status": "done",
             "book": {"book_id": "b1", "title": "Old"}}

    class SwapHarness(HarnessClient):
        def __init__(self):
            super().__init__("http://127.0.0.1:1")
            self.puts = 0

        async def fetch_graph(self, sid, **kw):
            return {"graph": graph, "source": "existing"}

        async def get_session(self, sid):
            # fetch 之后用户已换书
            return {"id": sid, "book": {"id": "b2", "title": "New"}}

        async def put_graph(self, sid, body):
            self.puts += 1
            return {"ok": True, "content_hash": "x"}

        async def book_toc(self, sid, use_cache=True):
            return {"id": "b2", "title": "New"}

        async def aclose(self):
            pass

    for push_back in (True, False):
        svc = Service(JsonStore(Path(tempfile.mkdtemp())), SwapHarness())
        r = await svc.import_session("s1", push_back=push_back)
        assert r.get("imported") is False, f"旧书图被当成有效导入: {r}"
        assert r.get("source") == "stale_book", r
        assert await svc.load_local("s1") is None, "旧书图不应落盘"
        assert "s1" not in svc.graphs, "旧书图不应进内存"
        await svc.aclose()


# S1：第一次复核通过、落盘后才换书 → 必须回滚，不得 imported:true 服务旧书
@pytest.mark.asyncio
async def test_book_swap_after_first_check_rolls_back(rng):
    from kgraph.harness_client import HarnessClient
    from kgraph.contract import validate_graph

    payload = rand_graph(rng, n=5)
    nodes, edges = validate_graph(payload)
    graph = {**payload, "nodes": nodes, "edges": edges, "status": "done",
             "book": {"book_id": "b1", "title": "Old"}}

    class MidSwapHarness(HarnessClient):
        def __init__(self):
            super().__init__("http://127.0.0.1:1")
            self.calls = 0

        async def fetch_graph(self, sid, **kw):
            return {"graph": graph, "source": "existing"}

        async def get_session(self, sid):
            self.calls += 1
            # 第一次复核时还是 b1，第二次（落盘后）已换成 b2
            bid = "b1" if self.calls == 1 else "b2"
            return {"id": sid, "book": {"id": bid, "title": bid}}

        async def put_graph(self, sid, body):
            return {"ok": True, "content_hash": "x"}

        async def book_toc(self, sid, use_cache=True):
            return {"id": "b2", "title": "b2"}

        async def aclose(self):
            pass

    for push_back in (True, False):
        svc = Service(JsonStore(Path(tempfile.mkdtemp())), MidSwapHarness())
        r = await svc.import_session("s1", push_back=push_back)
        assert r.get("imported") is False, f"未回滚: {r}"
        assert r.get("source") == "stale_book", r
        assert await svc.load_local("s1") is None, "旧书图仍在磁盘"
        assert "s1" not in svc.graphs, "旧书图仍在内存"
        await svc.aclose()


# 新边：accept_push 与 drop 并发不得让图复活
@pytest.mark.asyncio
async def test_accept_push_and_drop_do_not_resurrect(rng):
    svc = Service(JsonStore(Path(tempfile.mkdtemp())))
    payload = rand_graph(rng, n=5)
    await asyncio.gather(svc.accept_push("s1", payload), svc.drop("s1"))
    local = await svc.load_local("s1")
    assert bool(local) == ("s1" in svc.graphs), \
        f"状态不一致: disk={bool(local)} mem={'s1' in svc.graphs}"
    await svc.aclose()


@pytest.mark.asyncio
async def test_drop_then_import_is_consistent(rng):
    """串行 drop→import 应正常重建；import→drop 应彻底删除。"""
    from test_service import FakeHarness
    from kgraph.contract import validate_graph
    payload = rand_graph(rng, n=5)
    nodes, edges = validate_graph(payload)
    graph = {**payload, "nodes": nodes, "edges": edges, "status": "done"}
    fake = FakeHarness(graph)
    svc = Service(JsonStore(Path(tempfile.mkdtemp())), fake)
    await svc.import_session("s1")
    await svc.drop("s1")
    assert await svc.load_local("s1") is None
    r = await svc.import_session("s1")
    assert r["imported"] and await svc.load_local("s1") is not None
    await svc.drop("s1")
    assert await svc.load_local("s1") is None and "s1" not in svc.graphs
    await svc.aclose()