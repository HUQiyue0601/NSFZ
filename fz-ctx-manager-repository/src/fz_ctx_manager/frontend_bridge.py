"""前端 WS 桥：工具 schema 注册 + harness 反向调用前端工具（带超时）。

WS 协议（JSON 消息）：
→ 前端发: {"type":"register_tools","tools":[{name,description,parameters}]}
→ 前端发: {"type":"unregister_tools","names":[...]}
→ 前端发: {"type":"tool_result","call_id":"...","result":..., "error":null|"..."}
← 后端发: {"type":"tool_call","call_id":"...","name":"...","arguments":{...}}
← 后端发: {"type":"registered","names":[...]} / {"type":"error","message":"..."}
"""
from __future__ import annotations

import asyncio
import json
import uuid

from fastapi import WebSocket

from .config import settings
from .tools import Tool, ToolContext, ToolRegistry


class FrontendBridge:
    def __init__(self, registry: ToolRegistry):
        self.registry = registry
        self._pending: dict[str, asyncio.Future] = {}
        self._connections: dict[str, WebSocket] = {}
        self._conn_tools: dict[str, list[str]] = {}
        self._call_conn: dict[str, str] = {}  # call_id -> conn_id（断连时立即失败对应调用）

    async def handle(self, ws: WebSocket) -> None:
        await ws.accept()
        conn_id = uuid.uuid4().hex[:8]
        self._connections[conn_id] = ws
        self._conn_tools[conn_id] = []
        try:
            while True:
                raw = await ws.receive_text()
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    await ws.send_text(json.dumps({"type": "error", "message": "非法 JSON"}))
                    continue
                await self._dispatch(conn_id, ws, msg)
        except Exception:
            pass
        finally:
            self._cleanup(conn_id)

    async def _dispatch(self, conn_id: str, ws: WebSocket, msg: dict) -> None:
        if not isinstance(msg, dict):
            await ws.send_text(json.dumps({"type": "error", "message": "消息必须是 JSON 对象"}))
            return
        t = msg.get("type")
        if t == "register_tools":
            names = []
            for spec in msg.get("tools") or []:
                if not isinstance(spec, dict):
                    continue
                name = spec.get("name")
                if not name or not isinstance(name, str) or not isinstance(spec.get("parameters"), dict):
                    continue
                fname = f"frontend_{name}" if not name.startswith("frontend_") else name
                tool = Tool(
                    name=fname,
                    description=spec.get("description", ""),
                    parameters=spec["parameters"],
                    handler=self._make_handler(fname),
                    source="frontend",
                    allowed_for_subagents=False,
                )
                self.registry.register(tool)
                self._conn_tools[conn_id].append(fname)
                names.append(fname)
            await ws.send_text(json.dumps({"type": "registered", "names": names}))
        elif t == "unregister_tools":
            for name in msg.get("names") or []:
                # 只允许注销本连接注册的工具，防止跨连接恶意注销
                if name in self._conn_tools[conn_id]:
                    self.registry.unregister(name)
                    self._conn_tools[conn_id].remove(name)
        elif t == "tool_result":
            fut = self._pending.pop(msg.get("call_id", ""), None)
            if fut and not fut.done():
                if msg.get("error"):
                    fut.set_exception(RuntimeError(str(msg["error"])))
                else:
                    fut.set_result(msg.get("result"))

    def _make_handler(self, tool_name: str):
        async def handler(args: dict, ctx: ToolContext):
            return await self.call_frontend(tool_name, args)
        return handler

    async def call_frontend(self, name: str, args: dict) -> object:
        # 找到持有该工具的连接
        target: WebSocket | None = None
        target_conn: str | None = None
        for conn_id, names in self._conn_tools.items():
            if name in names and conn_id in self._connections:
                target = self._connections[conn_id]
                target_conn = conn_id
                break
        if target is None or target_conn is None:
            raise RuntimeError(f"前端工具 {name} 当前无可用连接")
        call_id = uuid.uuid4().hex
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[call_id] = fut
        self._call_conn[call_id] = target_conn
        try:
            await target.send_text(json.dumps({
                "type": "tool_call", "call_id": call_id, "name": name, "arguments": args,
            }, ensure_ascii=False))
        except Exception:
            self._pending.pop(call_id, None)
            self._call_conn.pop(call_id, None)
            raise RuntimeError(f"前端工具 {name} 调用发送失败（连接已断开）")
        try:
            return await asyncio.wait_for(fut, timeout=settings.frontend_tool_timeout)
        except asyncio.TimeoutError:
            raise RuntimeError(f"前端工具 {name} 调用超时（{settings.frontend_tool_timeout}s）")
        finally:
            self._pending.pop(call_id, None)
            self._call_conn.pop(call_id, None)

    def _cleanup(self, conn_id: str) -> None:
        self._connections.pop(conn_id, None)
        for name in self._conn_tools.pop(conn_id, []):
            self.registry.unregister(name)
        # 该连接上未完成的调用立即失败，不等超时
        for call_id in [cid for cid, c in self._call_conn.items() if c == conn_id]:
            fut = self._pending.pop(call_id, None)
            self._call_conn.pop(call_id, None)
            if fut and not fut.done():
                fut.set_exception(RuntimeError("前端连接已断开，工具调用中止"))

    def status(self) -> dict:
        return {
            "connections": len(self._connections),
            "tools": [n for names in self._conn_tools.values() for n in names],
        }