"""端到端 API 测试（httpx ASGITransport + mock 模型 + 随机书/消息）。"""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from fz_ctx_manager.app import create_app

from conftest import rand_book_md, rand_sentence, MockServer


async def make_client(data_dir, mock_base_url):
    app = create_app(data_dir)
    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient(transport=transport, base_url="http://test")
    # 手动走 lifespan
    from contextlib import AsyncExitStack
    stack = AsyncExitStack()
    await stack.enter_async_context(app.router.lifespan_context(app))
    return client, stack, app


async def add_mock_model(client, base_url, model_id="mock", context_window=128000):
    r = await client.post("/api/models", json={
        "id": model_id, "name": "mock-model", "base_url": base_url,
        "context_window": context_window,
    })
    assert r.status_code == 200, r.text
    return r.json()


async def wait_run_done(client, sid, timeout=30.0):
    """轮询事件历史直到 run.done。"""
    deadline = asyncio.get_event_loop().time() + timeout
    after = 0
    events = []
    while asyncio.get_event_loop().time() < deadline:
        app = client._transport.app  # type: ignore[attr-defined]
        s = app.state.fz.sessions.get(sid)
        new = s.bus.history(after)
        events.extend(new)
        if new:
            after = new[-1]["id"]
        if any(e["type"] == "run.done" for e in events):
            return events
        await asyncio.sleep(0.05)
    raise AssertionError(f"等待 run.done 超时；已收事件: {[e['type'] for e in events]}")


@pytest.mark.asyncio
async def test_full_flow_random_book(data_dir, mock_server, rng):
    client, stack, app = await make_client(data_dir, mock_server.base_url)
    async with stack, client:
        await add_mock_model(client, mock_server.base_url)
        title = rand_sentence(rng, 3)
        r = await client.post("/api/sessions", json={"title": title})
        sid = r.json()["id"]
        md, chapters = rand_book_md(rng, chapters=rng.randint(2, 6))
        r = await client.post(f"/api/sessions/{sid}/book",
                              files={"file": ("rand.md", md.encode(), "text/markdown")})
        assert r.status_code == 200, r.text
        info = r.json()
        assert info["chapters"] == len(chapters)
        # 读片段
        cid = next(iter(app.state.fz.sessions.get_book(sid).chunks))
        r = await client.get(f"/api/sessions/{sid}/book/chunks/{cid}")
        assert r.status_code == 200 and r.json()["text"]
        # 对话（带注入块）
        question = rand_sentence(rng, 6)
        r = await client.post(f"/api/sessions/{sid}/messages", json={
            "content": question,
            "context_blocks": [{"kind": "text", "label": "笔记", "text": rand_sentence(rng)}],
        })
        assert r.status_code == 200 and r.json()["accepted"]
        events = await wait_run_done(client, sid)
        types = [e["type"] for e in events]
        assert "message.delta" in types and "message.completed" in types
        # 409：并发同会话拒绝 —— 用慢脚本难以稳定触发，这里验证历史落盘
        r = await client.get(f"/api/sessions/{sid}/messages")
        msgs = r.json()["messages"]
        assert any(m["role"] == "user" and question in str(m["content"]) for m in msgs)
        assert any(m["role"] == "assistant" and "[mock讲解]" in m["content"] for m in msgs)
        # 重启恢复
        app2 = create_app(data_dir)
        async with app2.router.lifespan_context(app2):
            s2 = app2.state.fz.sessions.get(sid)
            assert s2.title == title and s2.messages
            assert app2.state.fz.sessions.get_book(sid) is not None


@pytest.mark.asyncio
async def test_tool_call_loop_read_book(data_dir, rng):
    script = [{"match": "READBOOK", "content": "", "tool_calls": [
        {"name": "read_book", "arguments": {}}]}]
    srv = MockServer(script).start()
    try:
        client, stack, app = await make_client(data_dir, srv.base_url)
        async with stack, client:
            await add_mock_model(client, srv.base_url)
            r = await client.post("/api/sessions", json={"title": "t"})
            sid = r.json()["id"]
            md, _ = rand_book_md(rng)
            r = await client.post(f"/api/sessions/{sid}/book",
                                  files={"file": ("b.md", md.encode(), "text/markdown")})
            assert r.status_code == 200, r.text
            await client.post(f"/api/sessions/{sid}/messages", json={"content": "READBOOK please"})
            events = await wait_run_done(client, sid)
            types = [e["type"] for e in events]
            assert "tool.call" in types and "tool.result" in types
            tr = next(e for e in events if e["type"] == "tool.result")
            assert tr["data"]["name"] == "read_book"
            # 无参 read_book 返回目录：证明工具真的读到了书（而非错误回填）
            assert "toc" in tr["data"]["result_preview"]
            # mock 收到工具结果后给出总结
            assert any(e["type"] == "message.completed" and "[mock总结]" in e["data"]["content"]
                       for e in events)
    finally:
        srv.stop()


@pytest.mark.asyncio
async def test_compression_random_history(data_dir, rng):
    srv = MockServer().start()
    try:
        client, stack, app = await make_client(data_dir, srv.base_url)
        async with stack, client:
            # 极小窗口强制触发压缩
            await add_mock_model(client, srv.base_url, context_window=600)
            r = await client.post("/api/sessions", json={"title": "c"})
            sid = r.json()["id"]
            fz = app.state.fz
            s = fz.sessions.get(sid)
            # 随机灌 12 轮历史
            for i in range(12):
                await fz.sessions.append_message(s, {"role": "user", "content": rand_sentence(rng, 30)})
                await fz.sessions.append_message(s, {"role": "assistant", "content": rand_sentence(rng, 30)})
            compressed = await fz.context.maybe_compress(s, "mock")
            assert compressed
            assert s.summary
            assert len(s.messages) == 12  # 保留最近6轮=12条（无 tool 消息，切点精确）
            assert any(e["type"] == "context.compressed" for e in s.bus.history())
            # 再压一次仍可叠加
            for i in range(12):
                await fz.sessions.append_message(s, {"role": "user", "content": rand_sentence(rng, 30)})
                await fz.sessions.append_message(s, {"role": "assistant", "content": rand_sentence(rng, 30)})
            assert await fz.context.maybe_compress(s, "mock")
    finally:
        srv.stop()


@pytest.mark.asyncio
async def test_subagent_async(data_dir, rng):
    srv = MockServer().start()
    try:
        client, stack, app = await make_client(data_dir, srv.base_url)
        async with stack, client:
            await add_mock_model(client, srv.base_url)
            r = await client.post("/api/sessions", json={"title": "sub"})
            sid = r.json()["id"]
            task = rand_sentence(rng, 8)
            r = await client.post(f"/api/sessions/{sid}/subagents", json={"task": task})
            rid = r.json()["id"]
            for _ in range(200):
                r = await client.get(f"/api/subagents/{rid}")
                if r.json()["status"] != "running":
                    break
                await asyncio.sleep(0.05)
            meta = r.json()
            assert meta["status"] == "done" and meta["result"]
            s = app.state.fz.sessions.get(sid)
            assert any(x["subagent_id"] == rid for x in s.pending_subagent_results)
    finally:
        srv.stop()


@pytest.mark.asyncio
async def test_graph_build_random_book(data_dir, rng):
    # mock 对抽取 prompt 返回固定结构 JSON（内容随机）；weight 故意给非法值验证归一
    nodes = [{"key": f"k{i}", "label": f"概念{i}", "type": "concept", "summary": rand_sentence(rng, 5)}
             for i in range(3)]
    edges = [
        {"source": "k0", "target": "k1", "relation": "prerequisite", "weight": 0.87, "evidence": "x"},
        {"source": "k0", "target": "k2", "relation": "similar", "weight": 0.62, "evidence": "y"},
        {"source": "k1", "target": "k2", "relation": "contrasts", "weight": 0.9, "evidence": "z"},
    ]
    script = [{"match": "抽取知识点", "content": json.dumps({"nodes": nodes, "edges": edges}, ensure_ascii=False)},
              # 第二阶段（全书连结）显式返回空边：不依赖"解析失败被容错吞掉"这个巧合
              {"match": "全书节点索引", "content": '{"edges": []}'}]
    srv = MockServer(script).start()
    try:
        client, stack, app = await make_client(data_dir, srv.base_url)
        async with stack, client:
            await add_mock_model(client, srv.base_url)
            r = await client.post("/api/sessions", json={"title": "g"})
            sid = r.json()["id"]
            md, chapters = rand_book_md(rng, chapters=rng.randint(2, 5))
            await client.post(f"/api/sessions/{sid}/book",
                              files={"file": ("g.md", md.encode(), "text/markdown")})
            r = await client.post(f"/api/sessions/{sid}/graph-build", json={"concurrency": 2})
            tid = r.json()["id"]
            for _ in range(300):
                r = await client.get(f"/api/graph-build/{tid}")
                if r.json()["status"] != "running":
                    break
                await asyncio.sleep(0.05)
            assert r.json()["status"] == "done", r.text
            r = await client.get(f"/api/sessions/{sid}/graph")
            g = r.json()
            assert g["status"] == "done"
            assert len(g["nodes"]) == 3  # 跨章去重后同名合并
            assert g["edges"] and g["nodes"][0]["sources"]
            from fz_ctx_manager.graph_builder import RELATION_WEIGHTS
            by_rel = {}
            for e in g["edges"]:
                assert e["relation"] in RELATION_WEIGHTS, e
                assert e["weight"] in RELATION_WEIGHTS[e["relation"]], e
                by_rel.setdefault(e["relation"], []).append(e["weight"])
            assert "contrasts" not in by_rel  # 旧名已映射
            assert 1.0 in by_rel.get("prerequisite", [])  # 0.87 → 最近档 1.0
            assert 0.7 in by_rel.get("similar", [])  # 0.62 → 0.7
            assert 0.9 in by_rel.get("contrast_value", [])
            # 抽取请求 temperature 应为低温非零
            temps = [c.get("temperature") for c in srv.app.state.calls if "抽取知识点" in str(c)]
            assert temps and all(t == 0.1 for t in temps)
    finally:
        srv.stop()


@pytest.mark.asyncio
async def test_models_crud_and_health(data_dir, mock_server, rng):
    client, stack, app = await make_client(data_dir, mock_server.base_url)
    async with stack, client:
        r = await client.get("/api/health")
        assert r.json()["ok"]
        mid = f"m-{rng.randint(0, 99999)}"
        await add_mock_model(client, mock_server.base_url, model_id=mid)
        r = await client.get("/api/models")
        assert any(m["id"] == mid and m["api_key"] in ("", "***") for m in r.json())
        # 非空 key 必须脱敏为 ***（边界：空 key 与非空 key）
        keyed = f"k-{rng.randint(0, 99999)}"
        r = await client.post("/api/models", json={
            "id": keyed, "name": "m", "base_url": mock_server.base_url,
            "api_key": "sk-secret-123",
        })
        assert r.status_code == 200 and r.json()["api_key"] == "***"
        r = await client.get("/api/models")
        assert all(m["api_key"] != "sk-secret-123" for m in r.json())
        r = await client.delete(f"/api/models/{keyed}")
        assert r.json()["deleted"]
        r = await client.delete(f"/api/models/{mid}")
        assert r.json()["deleted"]
        r = await client.delete(f"/api/models/{mid}")
        assert r.status_code == 404
        # 无模型时发消息 → 400
        r = await client.post("/api/sessions", json={"title": "x"})
        sid = r.json()["id"]
        r = await client.post(f"/api/sessions/{sid}/messages", json={"content": "hi"})
        assert r.status_code == 400


@pytest.mark.asyncio
async def test_conflict_409_while_running(data_dir, mock_server):
    """确定性验证文档约定的 409 状态冲突（注入运行中标记；靠时序触发不稳定）。"""
    client, stack, app = await make_client(data_dir, mock_server.base_url)
    async with stack, client:
        await add_mock_model(client, mock_server.base_url)
        r = await client.post("/api/sessions", json={"title": "busy"})
        sid = r.json()["id"]
        fz = app.state.fz
        fz.agent._running[sid] = "run-test"
        try:
            r = await client.post(f"/api/sessions/{sid}/messages", json={"content": "hi"})
            assert r.status_code == 409
            r = await client.delete(f"/api/sessions/{sid}")
            assert r.status_code == 409
            r = await client.post(f"/api/sessions/{sid}/compress")
            assert r.status_code == 409
            r = await client.post(f"/api/sessions/{sid}/book",
                                  files={"file": ("b.md", b"# t\n\nx", "text/markdown")})
            assert r.status_code == 409
        finally:
            fz.agent._running.pop(sid, None)