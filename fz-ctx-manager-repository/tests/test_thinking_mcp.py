"""思考模式适配的随机样本测试：reasoning 回传契约 / 思考开关 / 截断可见 / PUT 图归一 / MCP 超时与图片。"""
from __future__ import annotations

import asyncio
import base64
import json
import math

import httpx
import pytest

from fz_ctx_manager.app import create_app
from fz_ctx_manager.books import parse_txt_md
from fz_ctx_manager.graph_builder import GraphBuilder
from fz_ctx_manager.mcp_manager import MCPServerConfig, _result_to_text
from fz_ctx_manager.models import ModelConfig, ModelRegistry
from fz_ctx_manager.storage import JsonStore

from conftest import MockServer, rand_book_md, rand_sentence


async def make_client(data_dir):
    app = create_app(data_dir)
    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient(transport=transport, base_url="http://test")
    from contextlib import AsyncExitStack
    stack = AsyncExitStack()
    await stack.enter_async_context(app.router.lifespan_context(app))
    return client, stack, app


async def add_model(client, base_url, model_id="mock", **kw):
    body = {"id": model_id, "name": "mock-model", "base_url": base_url, **kw}
    r = await client.post("/api/models", json=body)
    assert r.status_code == 200, r.text
    return r.json()


async def wait_run_done(app, sid, timeout=30.0):
    deadline = asyncio.get_event_loop().time() + timeout
    after = 0
    events = []
    s = app.state.fz.sessions.get(sid)
    while asyncio.get_event_loop().time() < deadline:
        new = s.bus.history(after)
        events.extend(new)
        if new:
            after = new[-1]["id"]
        if any(e["type"] == "run.done" for e in events):
            return events
        await asyncio.sleep(0.05)
    raise AssertionError(f"等待 run.done 超时: {[e['type'] for e in events]}")


@pytest.mark.asyncio
async def test_reasoning_passback_strict_endpoint(data_dir, rng):
    """严格端点（缺 reasoning_content 即 400）下，多轮工具循环必须全通。"""
    script = [{"match": "TOOLME", "content": "", "tool_calls": [
        {"name": "read_book", "arguments": {}}]}]
    srv = MockServer(script, reasoning=True, strict_reasoning=True).start()
    try:
        client, stack, app = await make_client(data_dir)
        async with stack, client:
            await add_model(client, srv.base_url, thinking=True)
            sid = (await client.post("/api/sessions", json={"title": "r"})).json()["id"]
            md, _ = rand_book_md(rng)
            await client.post(f"/api/sessions/{sid}/book",
                              files={"file": ("b.md", md.encode(), "text/markdown")})
            # 轮1：工具循环（两个子请求都带 tools，历史 assistant 必须含 reasoning_content）
            await client.post(f"/api/sessions/{sid}/messages", json={"content": "TOOLME " + rand_sentence(rng, 4)})
            ev1 = await wait_run_done(app, sid)
            assert not [e for e in ev1 if e["type"] == "error"], [e for e in ev1 if e["type"] == "error"]
            assert any(e["type"] == "reasoning.delta" for e in ev1)
            assert any(e["type"] == "tool.call" for e in ev1)
            # 轮2：历史含上一轮 assistant（带/不带 tool_calls），仍须通过严格校验
            await client.post(f"/api/sessions/{sid}/messages", json={"content": rand_sentence(rng, 4)})
            ev2 = await wait_run_done(app, sid)
            assert not [e for e in ev2 if e["type"] == "error"], [e for e in ev2 if e["type"] == "error"]
            # 落盘历史里 assistant 均带 reasoning_content
            s = app.state.fz.sessions.get(sid)
            assistants = [m for m in s.messages if m["role"] == "assistant"]
            assert assistants and all("reasoning_content" in m for m in assistants)
            # mock 收到的每个带 tools 请求，历史 assistant 都有 reasoning_content
            for body in srv.app.state.calls:
                if body.get("tools"):
                    for m in body["messages"]:
                        if m.get("role") == "assistant":
                            assert "reasoning_content" in m
    finally:
        srv.stop()


@pytest.mark.asyncio
async def test_thinking_switch_and_extra_body(data_dir, rng):
    """模型配置 thinking/extra_body 透传；建图/压缩强制 thinking=False。"""
    srv = MockServer().start()
    try:
        client, stack, app = await make_client(data_dir)
        async with stack, client:
            await add_model(client, srv.base_url, thinking=True,
                            reasoning_effort="low", extra_body={"top_p": 0.97})
            sid = (await client.post("/api/sessions", json={"title": "t"})).json()["id"]
            md, _ = rand_book_md(rng, chapters=2)
            await client.post(f"/api/sessions/{sid}/book",
                              files={"file": ("b.md", md.encode(), "text/markdown")})
            await client.post(f"/api/sessions/{sid}/messages", json={"content": rand_sentence(rng)})
            await wait_run_done(app, sid)
            chat_bodies = [b for b in srv.app.state.calls if b.get("tools")]
            assert chat_bodies and all(b.get("thinking") == {"type": "enabled"} for b in chat_bodies)
            assert all(b.get("reasoning_effort") == "low" and b.get("top_p") == 0.97 for b in chat_bodies)
            # 建图：强制关思考
            nodes = [{"key": "k1", "label": f"概念{rng.randint(0, 999)}", "type": "concept", "summary": "s"}]
            srv.app.state.script = [{"match": "抽取知识点",
                                     "content": json.dumps({"nodes": nodes, "edges": []}, ensure_ascii=False)}]
            r = await client.post(f"/api/sessions/{sid}/graph-build", json={})
            tid = r.json()["id"]
            for _ in range(200):
                st = (await client.get(f"/api/graph-build/{tid}")).json()
                if st["status"] != "running":
                    break
                await asyncio.sleep(0.05)
            assert st["status"] == "done", st
            build_bodies = [b for b in srv.app.state.calls if "抽取知识点" in str(b.get("messages"))]
            assert build_bodies and all(b.get("thinking") == {"type": "disabled"} for b in build_bodies)
            assert all(b.get("temperature") == 0.1 for b in build_bodies)
    finally:
        srv.stop()


@pytest.mark.asyncio
async def test_truncation_visible(data_dir, rng):
    """finish_reason=length：子代理结果带截断提示；主循环发 message.truncated。"""
    from fastapi import FastAPI, Body
    from fastapi.responses import JSONResponse, StreamingResponse
    import uvicorn, threading, time

    # 独立 mock：非流式回 length+空内容；流式回 finish_reason=length 的规范 SSE。
    # （不能往已启动的 MockServer.app 加路由——router 已构建，后加不生效。）
    mock = FastAPI(telemetry={"tracing": False, "metrics": False, "logs": False})

    @mock.post("/v1/chat/completions")
    async def always_length(body: dict = Body(...)):
        if body.get("stream"):
            async def gen():
                final = {"id": "x", "object": "chat.completion.chunk", "created": 0,
                         "model": "m", "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]}
                yield f"data: {json.dumps(final)}\n\n"
                yield "data: [DONE]\n\n"
            return StreamingResponse(gen(), media_type="text/event-stream")
        return JSONResponse({"id": "x", "object": "chat.completion", "created": 0,
                             "model": "m", "choices": [{"index": 0, "finish_reason": "length",
                             "message": {"role": "assistant", "content": ""}}], "usage": {}})

    config = uvicorn.Config(mock, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(200):
        if server.started and server.servers:
            break
        time.sleep(0.05)
    port = server.servers[0].sockets[0].getsockname()[1]
    base_url = f"http://127.0.0.1:{port}/v1"
    try:
        client, stack, app = await make_client(data_dir)
        async with stack, client:
            await add_model(client, base_url)
            sid = (await client.post("/api/sessions", json={"title": "tr"})).json()["id"]
            # 主循环（流式）：message.truncated + completed.truncated
            await client.post(f"/api/sessions/{sid}/messages", json={"content": rand_sentence(rng)})
            events = await wait_run_done(app, sid)
            assert any(e["type"] == "message.truncated" for e in events)
            comp = next(e for e in events if e["type"] == "message.completed")
            assert comp["data"]["truncated"] is True
            # 子代理（非流式）：结果附截断提示
            r = await client.post(f"/api/sessions/{sid}/subagents", json={"task": rand_sentence(rng)})
            rid = r.json()["id"]
            for _ in range(200):
                meta = (await client.get(f"/api/subagents/{rid}")).json()
                if meta["status"] != "running":
                    break
                await asyncio.sleep(0.05)
            assert meta["status"] == "done"
            assert "max_tokens 上限" in meta["result"]
    finally:
        server.should_exit = True
        th.join(timeout=10)


@pytest.mark.asyncio
async def test_put_graph_sources_normalization(data_dir, rng):
    """PUT 图 sources 毒化防护：NaN/inf/bool page、非 str chunk_id 一律归一，GET 不再 500。"""
    srv = MockServer().start()
    try:
        client, stack, app = await make_client(data_dir)
        async with stack, client:
            await add_model(client, srv.base_url)
            sid = (await client.post("/api/sessions", json={"title": "g"})).json()["id"]
            md, _ = rand_book_md(rng, chapters=1)
            await client.post(f"/api/sessions/{sid}/book",
                              files={"file": ("b.md", md.encode(), "text/markdown")})
            payload = {"nodes": [
                {"id": "n1", "label": "甲", "sources": [
                    {"chapter": 1, "chunk_id": "c1-1", "page": float("nan")},
                    {"chapter": 1, "chunk_id": {"x": 1}, "page": True},
                    {"chapter": 1, "chunk_id": "c1-1", "page": float("inf")},
                    {"chapter": 1, "chunk_id": "c1-1", "page": "p3"},
                    {"chapter": 1, "chunk_id": "c1-1", "page": 42},
                ]},
                {"id": "n2", "label": "乙", "sources": []},
            ], "edges": []}
            # NaN 无法经标准 JSON 传输；用 httpx  content 手工序列化（allow_nan 默认 True）
            r = await client.put(f"/api/sessions/{sid}/graph",
                                 content=json.dumps(payload),  # json.dumps 默认输出 NaN
                                 headers={"Content-Type": "application/json"})
            assert r.status_code == 200, r.text
            g = (await client.get(f"/api/sessions/{sid}/graph")).json()
            assert g["status"] == "done"
            srcs = g["nodes"][0]["sources"]
            for s in srcs:
                assert s["chunk_id"] is None or isinstance(s["chunk_id"], str)
                if "page" in s:
                    assert isinstance(s["page"], (int, float)) and math.isfinite(s["page"])
            assert any(s.get("page") == 42 for s in srcs)
            # 落盘文件本身必须是严格 JSON（无 NaN 字面量）
            raw = (app.state.fz.store.root / f"graph-{sid}.json").read_text(encoding="utf-8")
            assert "NaN" not in raw and "Infinity" not in raw
    finally:
        srv.stop()


def test_md_empty_heading_no_zero_chapter(rng):
    """# 后紧跟 ## 不产生零片段章节。"""
    md = f"# {rand_sentence(rng, 2)}\n\n## {rand_sentence(rng, 2)}\n\n{rand_sentence(rng, 20)}\n\n# {rand_sentence(rng, 2)}\n\n{rand_sentence(rng, 20)}"
    book, _ = parse_txt_md(md.encode(), "x.md")
    assert all(ch.chunk_ids for ch in book.chapters)
    assert len(book.chapters) == 2


@pytest.mark.asyncio
async def test_mcp_tool_timeout_and_image_asset(tmp_path, rng):
    """MCP 工具超时回填错误；image block 落盘为资产并给 URL。"""
    from fz_ctx_manager.tools import ToolRegistry

    # 图片落盘
    png = base64.b64encode(bytes([137, 80, 78, 71]) + rng.randbytes(32)).decode()

    class Block:
        type = "image"
        data = png
        mime_type = "image/png"

    class Result:
        content = [Block()]
        structured_content = None
        is_error = False

    asset_dir = tmp_path / "assets"
    text = _result_to_text(Result(), asset_dir)
    assert "/api/assets/mcp-" in text
    files = list(asset_dir.glob("mcp-*.png"))
    assert len(files) == 1

    # 超时：起一个故意慢的 stdio MCP（python 睡眠脚本）
    import sys
    slow_server = tmp_path / "slow_mcp.py"
    slow_server.write_text("\n".join([
        "import json, sys, time",
        "for line in sys.stdin:",
        "    try: msg = json.loads(line)",
        "    except Exception: continue",
        "    m = msg.get('method'); i = msg.get('id')",
        "    if m == 'initialize':",
        "        r = {'protocolVersion': msg['params'].get('protocolVersion', '2025-06-18'),",
        "             'capabilities': {'tools': {}}, 'serverInfo': {'name': 'slow', 'version': '0'}}",
        "    elif m == 'tools/list':",
        "        r = {'tools': [{'name': 'nap', 'description': 'sleep', 'inputSchema': {'type': 'object'}}]}",
        "    elif m == 'tools/call':",
        "        time.sleep(30)",
        "        r = {'content': [{'type': 'text', 'text': 'done'}], 'isError': False}",
        "    elif m == 'ping':",
        "        r = {}",
        "    else:",
        "        r = {}",
        "    if i is not None:",
        "        sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': i, 'result': r}) + '\\n')",
        "        sys.stdout.flush()",
    ]), encoding="utf-8")
    from fz_ctx_manager.mcp_manager import MCPManager
    store = JsonStore(tmp_path / "data")
    registry = ToolRegistry()
    mgr = MCPManager(store, registry)
    cfg = MCPServerConfig(name="slow", transport="stdio", command=sys.executable,
                          args=[str(slow_server)], tool_timeout=1.0)
    st = await mgr.add(cfg, wait_ready=15)
    assert st["status"] == "connected", st
    from fz_ctx_manager.tools import ToolContext
    out = await registry.call("mcp_slow_nap", {}, ToolContext(session_id="s"))
    assert "超时" in out
    await mgr.aclose()


@pytest.mark.asyncio
async def test_thinking_rejection_fallback(data_dir, rng):
    """不支持 thinking 参数的严格端点（如官方 OpenAI 'Unrecognized request argument'）：
    建图/压缩/流式聊天去掉 thinking 降级重试一次即成功，而非整任务失败。"""
    from fastapi import FastAPI, Body
    from fastapi.responses import JSONResponse, StreamingResponse
    import uvicorn, threading, time

    mock = FastAPI(telemetry={"tracing": False, "metrics": False, "logs": False})
    seen = []

    @mock.post("/v1/chat/completions")
    async def chat(body: dict = Body(...)):
        seen.append(body)
        if "thinking" in body:
            return JSONResponse({"error": {
                "message": "Unrecognized request argument supplied: thinking",
                "type": "invalid_request_error"}}, status_code=400)
        content = json.dumps({"nodes": [{"key": "a", "label": f"概念{rng.randint(0, 999)}",
                                         "type": "concept", "summary": "s"}], "edges": []},
                             ensure_ascii=False)
        if body.get("stream"):
            async def gen():
                chunk = {"id": "x", "object": "chat.completion.chunk", "created": 0,
                         "model": "m", "choices": [{"index": 0, "delta": {"content": content},
                                                    "finish_reason": None}]}
                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                final = {"id": "x", "object": "chat.completion.chunk", "created": 0,
                         "model": "m", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
                yield f"data: {json.dumps(final)}\n\n"
                yield "data: [DONE]\n\n"
            return StreamingResponse(gen(), media_type="text/event-stream")
        return JSONResponse({"id": "x", "object": "chat.completion", "created": 0,
                             "model": "m", "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": content}}], "usage": {}})

    config = uvicorn.Config(mock, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(200):
        if server.started and server.servers:
            break
        time.sleep(0.05)
    port = server.servers[0].sockets[0].getsockname()[1]
    base_url = f"http://127.0.0.1:{port}/v1"
    try:
        client, stack, app = await make_client(data_dir)
        async with stack, client:
            await add_model(client, base_url, context_window=500)
            sid = (await client.post("/api/sessions", json={"title": "fb"})).json()["id"]
            md, _ = rand_book_md(rng, chapters=1)
            await client.post(f"/api/sessions/{sid}/book",
                              files={"file": ("b.md", md.encode(), "text/markdown")})
            # 建图（强制 thinking=False → 首次 400 → 去字段重试成功）
            r = await client.post(f"/api/sessions/{sid}/graph-build", json={})
            tid = r.json()["id"]
            for _ in range(200):
                st = (await client.get(f"/api/graph-build/{tid}")).json()
                if st["status"] != "running":
                    break
                await asyncio.sleep(0.05)
            assert st["status"] == "done", (st, st.get("progress"), seen[-2:])
            build_calls = [b for b in seen if "抽取知识点" in str(b.get("messages"))]
            assert len(build_calls) == 2
            assert "thinking" in build_calls[0] and "thinking" not in build_calls[1]
            # 压缩（同样强制关思考 → 降级重试）
            fz = app.state.fz
            s = fz.sessions.get(sid)
            for i in range(8):
                await fz.sessions.append_message(s, {"role": "user", "content": rand_sentence(rng, 30)})
                await fz.sessions.append_message(s, {"role": "assistant", "content": rand_sentence(rng, 30)})
            assert await fz.context.maybe_compress(s, "mock")
            assert s.summary
            # 流式聊天：thinking=True 配置在严格端点上也降级重试
            await add_model(client, base_url, model_id="on", thinking=True)
            await client.post(f"/api/sessions/{sid}/messages",
                              json={"content": rand_sentence(rng), "model_id": "on"})
            events = await wait_run_done(app, sid)
            assert not [e for e in events if e["type"] == "error"], events
            assert any(e["type"] == "message.completed" for e in events)
            stream_calls = [b for b in seen if b.get("stream") and b.get("model")]
            assert any("thinking" in b for b in stream_calls)
            assert any("thinking" not in b for b in stream_calls)
    finally:
        server.should_exit = True
        th.join(timeout=10)


@pytest.mark.asyncio
async def test_mcp_status_env_redacted(tmp_path):
    import sys
    from fz_ctx_manager.mcp_manager import MCPManager, MCPServerConfig
    from fz_ctx_manager.tools import ToolRegistry
    store = JsonStore(tmp_path / "data")
    mgr = MCPManager(store, ToolRegistry())
    cfg = MCPServerConfig(name="x", transport="stdio", command=sys.executable,
                          args=["-c", "import time; time.sleep(3600)"],
                          env={"SECRET_TOKEN": "super-secret"}, tool_timeout=5)
    # 进程不是 MCP server，会 error，但 status 仍应脱敏
    st = await mgr.add(cfg, wait_ready=3)
    assert "super-secret" not in json.dumps(st)
    assert st["config"]["env"].get("SECRET_TOKEN") == "***"
    await mgr.aclose()