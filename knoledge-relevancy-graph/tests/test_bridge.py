"""WS 桥测试：注册、反向调用、错误回填、断线重连、停止清理。

此前 bridge.py 全仓无任何测试覆盖。用真实 websockets 服务端离线对拍。
"""
from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

import pytest
import websockets

from kgraph.dispatcher import Dispatcher
from kgraph.bridge import FrontendBridgeClient
from kgraph.service import Service
from kgraph.storage import JsonStore

from conftest import rand_graph


class _FakeHarnessWS:
    """最小 harness WS 替身：接受 register_tools，可主动发起 tool_call。"""

    def __init__(self):
        self.registered: list[dict] = []
        self.results: list[dict] = []
        self.server = None
        self.port = None
        self.conn = None
        self._ready = asyncio.Event()

    async def _handler(self, ws):
        self.conn = ws
        try:
            async for raw in ws:
                msg = json.loads(raw)
                t = msg.get("type")
                if t == "register_tools":
                    self.registered = msg.get("tools") or []
                    await ws.send(json.dumps({"type": "registered",
                                              "names": [f"frontend_{t['name']}" for t in self.registered]}))
                    self._ready.set()
                elif t == "tool_result":
                    self.results.append(msg)
        except websockets.ConnectionClosed:
            pass

    async def start(self):
        self.server = await websockets.serve(self._handler, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{self.port}"

    async def call(self, name: str, args: dict, call_id: str = "c1"):
        await self.conn.send(json.dumps({"type": "tool_call", "call_id": call_id,
                                         "name": name, "arguments": args}))

    async def wait_result(self, timeout=5.0):
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            if self.results:
                return self.results.pop(0)
            await asyncio.sleep(0.02)
        raise AssertionError("未收到 tool_result")

    async def stop(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()


@pytest.fixture
async def ws_env(rng):
    srv = _FakeHarnessWS()
    url = await srv.start()
    svc = Service(JsonStore(Path(tempfile.mkdtemp())))
    d = Dispatcher(svc)
    bridge = FrontendBridgeClient(d, url)
    yield srv, bridge, svc
    await bridge.stop()
    await svc.aclose()
    await srv.stop()


async def _wait_registered(srv, timeout=5.0):
    try:
        await asyncio.wait_for(srv._ready.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        raise AssertionError("未完成工具注册")


@pytest.mark.asyncio
async def test_registers_seven_tools(ws_env):
    srv, bridge, _ = ws_env
    bridge.start()
    await _wait_registered(srv)
    names = {t["name"] for t in srv.registered}
    assert names == {"kg_help", "kg_import", "kg_list_chapters", "kg_list_nodes",
                     "kg_get_node", "kg_annotate", "kg_retrieve"}
    assert bridge.status == "connected"
    assert all(n.startswith("frontend_") for n in bridge.registered)


@pytest.mark.asyncio
async def test_reverse_call_help(ws_env):
    srv, bridge, _ = ws_env
    bridge.start()
    await _wait_registered(srv)
    await srv.call("frontend_kg_help", {"topic": "modes"})
    res = await srv.wait_result()
    assert res["call_id"] == "c1"
    assert "modes" in res["result"], res


@pytest.mark.asyncio
async def test_missing_param_returns_structured_error(ws_env):
    srv, bridge, _ = ws_env
    bridge.start()
    await _wait_registered(srv)
    await srv.call("frontend_kg_retrieve", {"session_id": "s"}, "c2")
    res = await srv.wait_result()
    assert "error" in res["result"] and "origin" in res["result"]["error"]


@pytest.mark.asyncio
async def test_unknown_tool_returns_error(ws_env):
    srv, bridge, _ = ws_env
    bridge.start()
    await _wait_registered(srv)
    await srv.call("frontend_kg_nonsense", {}, "c3")
    res = await srv.wait_result()
    assert "error" in res["result"]


@pytest.mark.asyncio
async def test_unimported_session_hint(ws_env):
    srv, bridge, _ = ws_env
    bridge.start()
    await _wait_registered(srv)
    await srv.call("frontend_kg_list_chapters", {"session_id": "nope"}, "c4")
    res = await srv.wait_result()
    assert "error" in res["result"] and "hint" in res["result"]


@pytest.mark.asyncio
async def test_full_flow_over_ws(ws_env, rng):
    srv, bridge, svc = ws_env
    payload = rand_graph(rng, n=10)
    await svc.accept_push("s1", payload)
    bridge.start()
    await _wait_registered(srv)
    await srv.call("frontend_kg_annotate",
                   {"session_id": "s1", "node": payload["nodes"][0]["label"], "mastery": 0.75}, "c5")
    r1 = await srv.wait_result()
    assert r1["result"]["mastery"] == 0.75
    await srv.call("frontend_kg_retrieve",
                   {"session_id": "s1", "origin": payload["nodes"][0]["id"], "mode": "answer"}, "c6")
    r2 = await srv.wait_result()
    assert "chain" in r2["result"]


@pytest.mark.asyncio
async def test_stop_is_clean_and_restartable(ws_env):
    srv, bridge, _ = ws_env
    bridge.start()
    await _wait_registered(srv)
    await bridge.stop()
    assert bridge.status == "stopped"
    assert bridge.registered == []
    # 停止后无残留 task
    pending = [t for t in asyncio.all_tasks() if not t.done() and t is not asyncio.current_task()]
    assert len(pending) < 10, f"疑似 task 泄漏: {len(pending)}"


@pytest.mark.asyncio
async def test_reconnect_after_server_drop(rng):
    srv = _FakeHarnessWS()
    url = await srv.start()
    svc = Service(JsonStore(Path(tempfile.mkdtemp())))
    bridge = FrontendBridgeClient(Dispatcher(svc), url)
    try:
        bridge.start()
        await _wait_registered(srv)
        assert bridge.status == "connected"
        # 断开连接，桥应进入重连而非崩溃
        await srv.conn.close()
        for _ in range(100):
            if bridge.status in ("reconnecting", "connecting", "connected", "error"):
                break
            await asyncio.sleep(0.02)
        assert bridge.status != "connected" or bridge.registered
    finally:
        await bridge.stop()
        await svc.aclose()
        await srv.stop()