"""服务层与工具层随机样本测试：入库幂等、筛选、标注迁移、防回环、错误处理。"""
from __future__ import annotations

import random
import tempfile
from pathlib import Path

import pytest

from kgraph.annotations import AnnotationStore
from kgraph.contract import graph_content_hash, validate_graph
from kgraph.dispatcher import Dispatcher
from kgraph.harness_client import HarnessClient, HarnessError
from kgraph.scheduler import update_sm2, urgency, is_due, MIN_EASE
from kgraph.service import Service
from kgraph.storage import JsonStore

from conftest import rand_graph, rand_annotations, rand_chain_graph


class FakeHarness(HarnessClient):
    """离线替身：记录调用次数，验证幂等与防回环。不发起真实网络。"""

    def __init__(self, graph: dict | None = None):
        super().__init__("http://127.0.0.1:1")
        self._graph = graph
        self.calls: dict[str, int] = {}
        self.put_bodies: list[dict] = []
        self.chunks: dict[str, dict] = {}

    def _tick(self, k):
        self.calls[k] = self.calls.get(k, 0) + 1

    async def get_session(self, sid):
        self._tick("get_session")
        bid = ((self._graph or {}).get("book") or {}).get("book_id") or "b-fake"
        return {"id": sid, "book": {"id": bid, "title": "假书", "format": "md"}}

    async def get_graph(self, sid):
        self._tick("get_graph")
        return self._graph or {"status": "none", "tasks": []}

    async def put_graph(self, sid, payload):
        self._tick("put_graph")
        self.put_bodies.append(payload)
        nodes, edges = validate_graph(payload)
        h = graph_content_hash(nodes, edges)
        self._graph = {**payload, "status": "done", "origin": "external", "content_hash": h}
        return {"ok": True, "origin": "external", "content_hash": h,
                "nodes": len(nodes), "edges": len(edges)}

    async def start_build(self, sid, model_id=None, concurrency=3):
        self._tick("start_build")
        return {"id": "gb-fake", "status": "running"}

    async def wait_build(self, task_id, timeout=None, interval=1.0):
        self._tick("wait_build")
        return {"id": task_id, "status": "done"}

    async def fetch_graph(self, sid, *, force_build=False, model_id=None,
                          concurrency=3, wait=True, wait_budget=None):
        self._tick("fetch_graph")
        cur = await self.get_graph(sid)
        if cur.get("status") == "done" and cur.get("nodes") and not force_build:
            return {"graph": cur, "source": "existing"}
        await self.start_build(sid, model_id, concurrency)
        if self._graph is None:
            raise HarnessError("fake: 无图可建")
        return {"graph": self._graph, "source": "built"}

    async def book_toc(self, sid):
        self._tick("book_toc")
        return {"id": "b1", "title": "假书", "format": "md"}

    async def get_chunk(self, sid, cid):
        self._tick("get_chunk")
        if cid not in self.chunks:
            raise HarnessError("片段不存在")
        return self.chunks[cid]

    async def aclose(self):
        pass


def _service(rng, graph=None):
    tmp = Path(tempfile.mkdtemp())
    fake = FakeHarness(graph)
    svc = Service(JsonStore(tmp), fake)
    return svc, fake


# ---------- SM-2 ----------

def test_sm2_random_sequences(rng):
    for _ in range(200):
        e, i, r = 2.5, 0.0, 0
        for _ in range(rng.randint(3, 12)):
            q = rng.randint(0, 5)
            e2, i2, r2 = update_sm2(e, i, r, q)
            assert e2 >= MIN_EASE - 1e-9
            assert i2 >= 1.0
            if q < 3:
                assert r2 == 0 and i2 == 1.0
            else:
                assert r2 == r + 1
            e, i, r = e2, i2, r2


def test_urgency_bounds_and_monotone(rng):
    now = 1_800_000_000.0
    for _ in range(200):
        m = rng.choice([None, 0.0, 0.25, 0.5, 0.75, 1.0])
        rc = rng.randint(0, 10)
        due = rng.choice([None, now - rng.uniform(0, 90) * 86400, now + rng.uniform(0, 90) * 86400])
        u = urgency(m, due, rc, now)
        assert 0.0 <= u <= 1.0
    # 逾期越久越紧迫
    a = urgency(0.25, now - 86400, 0, now)
    b = urgency(0.25, now - 30 * 86400, 0, now)
    assert b > a
    # 掌握越好越不急
    assert urgency(1.0, now - 86400, 3, now) < urgency(0.0, now - 86400, 0, now)


# ---------- 入库幂等与防回环 ----------

@pytest.mark.asyncio
async def test_import_idempotent_no_rebuild(rng):
    payload = rand_graph(rng)
    nodes, edges = validate_graph(payload)
    graph = {**payload, "nodes": nodes, "edges": edges, "status": "done"}
    svc, fake = _service(rng, graph)
    r1 = await svc.import_session("s1")
    assert r1["imported"] and r1["source"] == "existing"
    builds_after_first = fake.calls.get("start_build", 0)
    for _ in range(5):
        r = await svc.import_session("s1")
        assert r["imported"]
    assert fake.calls.get("start_build", 0) == builds_after_first, "幂等：不得重复触发 LLM 建图"
    await svc.aclose()


@pytest.mark.asyncio
async def test_push_back_loop_prevention(rng):
    payload = rand_graph(rng)
    nodes, edges = validate_graph(payload)
    graph = {**payload, "nodes": nodes, "edges": edges, "status": "done"}
    svc, fake = _service(rng, graph)
    r1 = await svc.import_session("s1", push_back=True)
    assert r1["pushed"] and r1["pushed"].get("ok")
    puts_after_first = fake.calls.get("put_graph", 0)
    r2 = await svc.import_session("s1", push_back=True)
    assert r2["skipped_push_reason"] == "already_ours", r2
    assert fake.calls.get("put_graph", 0) == puts_after_first, "拉回自己的产物不应再 PUT"
    await svc.aclose()


@pytest.mark.asyncio
async def test_force_build_triggers_rebuild(rng):
    payload = rand_graph(rng)
    nodes, edges = validate_graph(payload)
    svc, fake = _service(rng, {**payload, "nodes": nodes, "edges": edges, "status": "done"})
    await svc.import_session("s1")
    before = fake.calls.get("start_build", 0)
    await svc.import_session("s1", force_build=True)
    assert fake.calls.get("start_build", 0) == before + 1
    await svc.aclose()


@pytest.mark.asyncio
async def test_annotation_survives_rebuild(rng):
    """node id 变化但 label 不变时，标注必须保留。"""
    payload = rand_graph(rng, n=12)
    nodes, edges = validate_graph(payload)
    svc, fake = _service(rng, {**payload, "nodes": nodes, "edges": edges, "status": "done"})
    await svc.import_session("s1")
    labels = [n["label"] for n in nodes]
    marked = rng.sample(labels, min(5, len(labels)))
    for lb in marked:
        await svc.annotations.annotate("s1", lb, mastery=rng.choice([0.0, 0.5, 1.0]))
    # 重建：id 全变，label 不变
    renamed = [{**n, "id": f"z{n['id']}"} for n in nodes]
    remap = {n["id"]: f"z{n['id']}" for n in nodes}
    re_edges = [{**e, "source": remap[e["source"]], "target": remap[e["target"]]} for e in edges]
    fake._graph = {"nodes": renamed, "edges": re_edges, "status": "done"}
    r = await svc.import_session("s1", force_build=True)
    assert r["annotations_kept"] == len(marked), r
    g = await svc.require("s1")
    for lb in marked:
        a = await svc.annotations.peek("s1", lb)
        assert a is not None and a.mastery is not None
    await svc.aclose()


# ---------- 筛选 ----------

@pytest.mark.asyncio
async def test_list_nodes_filters_random(rng):
    for _ in range(15):
        payload = rand_graph(rng, n=rng.randint(10, 40), chapters=4)
        svc, fake = _service(rng)
        await svc.accept_push("s1", payload)
        await rand_annotations(rng, svc.annotations, "s1",
                               [n["label"] for n in payload["nodes"]], coverage=0.6)
        allr = await svc.list_nodes("s1", limit=1000)
        assert allr["total"] == len(payload["nodes"])
        ch = rng.randint(1, 4)
        chr_ = await svc.list_nodes("s1", chapter=ch, limit=1000)
        for n in chr_["nodes"]:
            assert ch in n["chapters"]
        un = await svc.list_nodes("s1", unannotated_only=True, limit=1000)
        for n in un["nodes"]:
            assert n["mastery"] is None
        lo = await svc.list_nodes("s1", mastery_max=0.25, limit=1000)
        for n in lo["nodes"]:
            assert (0.5 if n["mastery"] is None else n["mastery"]) <= 0.25
        rv = await svc.list_nodes("s1", review_value_min=0.7, limit=1000)
        for n in rv["nodes"]:
            assert n["review_value"] is not None and n["review_value"] >= 0.7
        await svc.aclose()


@pytest.mark.asyncio
async def test_list_nodes_pagination_and_sort(rng):
    payload = rand_graph(rng, n=30)
    svc, _ = _service(rng)
    await svc.accept_push("s1", payload)
    full = await svc.list_nodes("s1", limit=1000, sort_by="label")
    labels = [n["label"] for n in full["nodes"]]
    assert labels == sorted(labels)
    p1 = await svc.list_nodes("s1", limit=10, offset=0, sort_by="label")
    p2 = await svc.list_nodes("s1", limit=10, offset=10, sort_by="label")
    assert [n["id"] for n in p1["nodes"]] == [n["id"] for n in full["nodes"][:10]]
    assert [n["id"] for n in p2["nodes"]] == [n["id"] for n in full["nodes"][10:20]]
    assert p1["total"] == p2["total"] == full["total"]
    await svc.aclose()


# ---------- 工具层 ----------

@pytest.mark.asyncio
async def test_dispatcher_prefix_variants(rng):
    svc, _ = _service(rng)
    d = Dispatcher(svc)
    for name in ("kg_help", "frontend_kg_help", "help", "frontend_help"):
        r = await d.call(name, {"topic": "quality"})
        assert "quality_scale" in r, (name, r)
    await svc.aclose()


@pytest.mark.asyncio
async def test_dispatcher_errors_structured(rng):
    svc, _ = _service(rng)
    d = Dispatcher(svc)
    r = await d.call("kg_list_chapters", {"session_id": "missing"})
    assert "error" in r and "hint" in r
    r2 = await d.call("kg_retrieve", {"session_id": "s"})
    assert "error" in r2
    r3 = await d.call("kg_bogus_tool", {})
    assert "error" in r3
    await svc.aclose()


@pytest.mark.asyncio
async def test_dispatcher_full_flow_random(rng):
    for _ in range(10):
        payload = rand_graph(rng, n=rng.randint(8, 30))
        svc, _ = _service(rng)
        d = Dispatcher(svc)
        await svc.accept_push("s1", payload)
        ch = await d.call("kg_list_chapters", {"session_id": "s1"})
        assert ch["chapters"]
        node = rng.choice(payload["nodes"])
        an = await d.call("kg_annotate", {"session_id": "s1", "node": node["label"],
                                          "mastery": rng.choice([0.0, 0.5, 1.0]),
                                          "quality": rng.randint(0, 5)})
        assert an.get("mastery") is not None
        bulk = await d.call("kg_annotate", {"session_id": "s1", "items": [
            {"node": n["label"], "rarity": 0.9} for n in payload["nodes"][:3]]})
        assert bulk["updated"] == min(3, len(payload["nodes"])) and not bulk["errors"]
        gn = await d.call("kg_get_node", {"session_id": "s1", "node": node["id"]})
        assert gn["id"] == node["id"]
        rt = await d.call("kg_retrieve", {"session_id": "s1", "origin": node["label"],
                                          "mode": rng.choice(["learn", "review", "answer", "survey"])})
        assert "chain" in rt
        await svc.aclose()


@pytest.mark.asyncio
async def test_query_compat_snippets(rng):
    payload = rand_graph(rng, n=10)
    svc, fake = _service(rng)
    await svc.accept_push("s1", payload)
    target = payload["nodes"][0]
    cid = target["sources"][0]["chunk_id"]
    fake.chunks[cid] = {"chunk_id": cid, "chapter": target["sources"][0]["chapter"],
                        "page": 7, "text": f"前文……{target['label']}……后文解释内容"}
    r = await svc.query_compat("s1", target["label"], top_k=3)
    assert r["nodes"], r
    assert any(s["chunk_id"] == cid for s in r["snippets"]), r["snippets"]
    await svc.aclose()


@pytest.mark.asyncio
async def test_query_compat_unimported_returns_empty(rng):
    svc, _ = _service(rng)
    r = await svc.query_compat("nope", "任意查询")
    assert r["nodes"] == [] and r["edges"] == [] and "note" in r
    await svc.aclose()


@pytest.mark.asyncio
async def test_multi_session_isolation(rng):
    svc, _ = _service(rng)
    p1, p2 = rand_graph(rng, n=8), rand_graph(rng, n=8)
    await svc.accept_push("sA", p1)
    await svc.accept_push("sB", p2)
    await svc.annotations.annotate("sA", p1["nodes"][0]["label"], mastery=1.0)
    a = await svc.list_nodes("sA", limit=1000)
    b = await svc.list_nodes("sB", limit=1000)
    assert a["total"] == len(p1["nodes"]) and b["total"] == len(p2["nodes"])
    assert {n["id"] for n in a["nodes"]} == {n["id"] for n in p1["nodes"]}
    await svc.drop("sA")
    assert (await svc.load_local("sA")) is None
    assert (await svc.load_local("sB")) is not None
    await svc.aclose()


@pytest.mark.asyncio
async def test_restart_recovery(rng):
    tmp = Path(tempfile.mkdtemp())
    payload = rand_graph(rng, n=10)
    svc = Service(JsonStore(tmp), FakeHarness())
    await svc.accept_push("s1", payload)
    lb = payload["nodes"][0]["label"]
    await svc.annotations.annotate("s1", lb, mastery=0.75, quality=4)
    await svc.aclose()
    svc2 = Service(JsonStore(tmp), FakeHarness())
    g = await svc2.load_local("s1")
    assert g is not None and len(g.nodes) == len(payload["nodes"])
    a = await svc2.annotations.peek("s1", lb)
    assert a is not None and a.mastery == 0.75 and a.review_count >= 1
    await svc2.aclose()