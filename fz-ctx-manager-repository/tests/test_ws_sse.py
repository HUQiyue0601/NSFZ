"""前端 WS 工具桥 + SSE 事件流的集成测试（真实 uvicorn 端口 + 随机样本）。"""
from __future__ import annotations

import asyncio
import json
import threading
import time

import httpx
import pytest
import uvicorn
import websockets

from fz_ctx_manager.app import create_app

from conftest import rand_book_md, rand_sentence, MockServer


class LiveServer:
    def __init__(self, app):
        self.config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
        self.server = uvicorn.Server(self.config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self):
        self.thread.start()
        for _ in range(200):
            if self.server.started and self.server.servers:
                self.port = self.server.servers[0].sockets[0].getsockname()[1]
                return self
            time.sleep(0.05)
        raise RuntimeError("服务启动失败")

    def stop(self):
        self.server.should_exit = True
        self.thread.join(timeout=10)


@pytest.mark.asyncio
async def test_frontend_ws_tool_roundtrip(data_dir, rng):
    # mock 模型收到含 QUIZ 的提问就调用前端工具
    script = [{"match": "QUIZ", "content": "", "tool_calls": [
        {"name": "frontend_quiz", "arguments": {"question": "1+1=?"}}]}]
    mock = MockServer(script).start()
    live = None
    try:
        app = create_app(data_dir)
        live = LiveServer(app).start()
        base = f"http://127.0.0.1:{live.port}"
        async with httpx.AsyncClient(base_url=base, timeout=30) as client:
            await client.post("/api/models", json={"id": "mock", "name": "m", "base_url": mock.base_url})
            sid = (await client.post("/api/sessions", json={"title": "ws"})).json()["id"]
            ws_url = f"ws://127.0.0.1:{live.port}/ws/frontend"
            async with websockets.connect(ws_url) as ws:
                await ws.send(json.dumps({"type": "register_tools", "tools": [{
                    "name": "quiz", "description": "出题",
                    "parameters": {"type": "object", "properties": {"question": {"type": "string"}},
                                   "required": ["question"]}}]}))
                reg = json.loads(await asyncio.wait_for(ws.recv(), 10))
                assert reg["type"] == "registered" and "frontend_quiz" in reg["names"]
                # 健康检查应能看到前端工具
                health = (await client.get("/api/health")).json()
                assert "frontend_quiz" in health["tools"]
                # 发起对话，mock 将调用 frontend_quiz
                q = "QUIZ " + rand_sentence(rng, 4)
                r = await client.post(f"/api/sessions/{sid}/messages", json={"content": q})
                assert r.status_code == 200
                call = json.loads(await asyncio.wait_for(ws.recv(), 20))
                assert call["type"] == "tool_call" and call["name"] == "frontend_quiz"
                assert call["arguments"]["question"] == "1+1=?"
                answer = {"answer": rng.randint(0, 9)}
                await ws.send(json.dumps({"type": "tool_result", "call_id": call["call_id"],
                                          "result": answer}))
                # 等 run.done（SSE 真实流）
                got_done = False
                got_types = []
                async with client.stream("GET", f"/api/sessions/{sid}/events") as resp:
                    assert resp.status_code == 200
                    assert resp.headers["content-type"].startswith("text/event-stream")
                    async for line in resp.aiter_lines():
                        if line.startswith("event: "):
                            et = line[7:]
                            got_types.append(et)
                            if et == "run.done":
                                got_done = True
                                break
                assert got_done, got_types
                assert "tool.call" in got_types and "tool.result" in got_types
                # 工具结果应进入历史
                msgs = (await client.get(f"/api/sessions/{sid}/messages")).json()["messages"]
                tool_msgs = [m for m in msgs if m.get("role") == "tool"]
                assert any(str(answer["answer"]) in m["content"] for m in tool_msgs)
            # WS 断开后工具应注销（轮询等待，避免固定 sleep 在慢机器上偶发失败）
            for _ in range(60):
                health = (await client.get("/api/health")).json()
                if "frontend_quiz" not in health["tools"]:
                    break
                await asyncio.sleep(0.05)
            assert "frontend_quiz" not in health["tools"]
    finally:
        if live:
            live.stop()
        mock.stop()


@pytest.mark.asyncio
async def test_sse_after_id_replay_no_duplicates(data_dir, rng):
    mock = MockServer().start()
    live = None
    try:
        app = create_app(data_dir)
        live = LiveServer(app).start()
        base = f"http://127.0.0.1:{live.port}"
        async with httpx.AsyncClient(base_url=base, timeout=30) as client:
            await client.post("/api/models", json={"id": "mock", "name": "m", "base_url": mock.base_url})
            sid = (await client.post("/api/sessions", json={"title": "sse"})).json()["id"]
            await client.post(f"/api/sessions/{sid}/messages", json={"content": rand_sentence(rng)})
            # 收全量事件
            ids = []
            async with client.stream("GET", f"/api/sessions/{sid}/events") as resp:
                async for line in resp.aiter_lines():
                    if line.startswith("id: "):
                        ids.append(int(line[4:]))
                    if line.startswith("event: run.done"):
                        break
            assert ids and ids == sorted(set(ids))  # 单调无重复
            # after_id 回放：只返回更大的 id
            mid = ids[len(ids) // 2]
            replay = []
            async with client.stream("GET", f"/api/sessions/{sid}/events?after_id={mid}") as resp:
                async for line in resp.aiter_lines():
                    if line.startswith("id: "):
                        replay.append(int(line[4:]))
                    if line.startswith("event: run.done"):
                        break
            assert replay and all(i > mid for i in replay)
            assert replay == sorted(set(replay))
    finally:
        if live:
            live.stop()
        mock.stop()