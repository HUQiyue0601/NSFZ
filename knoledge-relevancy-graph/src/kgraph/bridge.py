"""WS 客户端：连 harness /ws/frontend 注册工具并响应反向调用。

协议见 harness docs/接口文档.md §6。断线自动重连（指数退避）。
已知限制：该通道注册的工具不参与子代理（harness 侧 allowed_for_subagents=False）。
"""
from __future__ import annotations

import asyncio
import json
import time

import websockets

from .config import settings
from .dispatcher import Dispatcher


class FrontendBridgeClient:
    def __init__(self, dispatcher: Dispatcher, harness_url: str | None = None):
        self.dispatcher = dispatcher
        base = (harness_url or settings.harness_url).rstrip("/")
        self.ws_url = base.replace("https://", "wss://").replace("http://", "ws://") + "/ws/frontend"
        self.status = "idle"
        self.error = ""
        self.registered: list[str] = []
        self.calls = 0
        self.last_call_at: float | None = None
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._ws = None
        self._inflight: set[asyncio.Task] = set()

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._stop.set()
        ws = self._ws
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        if self._task:
            try:
                await asyncio.wait_for(asyncio.shield(self._task), timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            except Exception:
                pass
        # 等在途工具调用收尾（最多 2s），避免结果丢失/任务悬空
        pending = [t for t in self._inflight if not t.done()]
        if pending:
            try:
                await asyncio.wait(pending, timeout=2)
            except Exception:
                pass
            for t in pending:
                if not t.done():
                    t.cancel()
        self._inflight.clear()
        self.status = "stopped"

    async def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                self.status = "connecting"
                async with websockets.connect(self.ws_url, max_size=8 * 1024 * 1024) as ws:
                    self._ws = ws
                    specs = self.dispatcher.specs()
                    await ws.send(json.dumps({"type": "register_tools", "tools": specs},
                                             ensure_ascii=False))
                    self.status = "connected"
                    self.error = ""
                    backoff = 1.0
                    await self._serve(ws)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.status = "error"
                self.error = f"{type(e).__name__}: {e}"
            finally:
                self._ws = None
                self.registered = []
            if self._stop.is_set():
                break
            self.status = "reconnecting"
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, 30.0)
        self.status = "stopped"

    async def _serve(self, ws) -> None:
        async for raw in ws:
            if self._stop.is_set():
                return
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue
            t = msg.get("type")
            if t == "registered":
                self.registered = msg.get("names") or []
            elif t == "tool_call":
                # 持有引用并在完成后回收：裸 create_task 的任务可能被 GC，
                # 且 stop() 无法等待在途调用（长 import 会被硬断）。
                task = asyncio.create_task(self._handle_call(ws, msg))
                self._inflight.add(task)
                task.add_done_callback(self._inflight.discard)
            elif t == "error":
                self.error = str(msg.get("message", ""))[:300]

    async def _handle_call(self, ws, msg: dict) -> None:
        call_id = msg.get("call_id")
        name = msg.get("name", "")
        args = msg.get("arguments") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args or "{}")
            except json.JSONDecodeError:
                args = {}
        if not isinstance(args, dict):
            args = {}
        self.calls += 1
        self.last_call_at = time.time()
        try:
            result = await self.dispatcher.call(name, args)
            payload = {"type": "tool_result", "call_id": call_id, "result": result}
        except asyncio.CancelledError:
            raise
        except Exception as e:
            payload = {"type": "tool_result", "call_id": call_id,
                       "error": f"{type(e).__name__}: {e}"}
        try:
            await ws.send(json.dumps(payload, ensure_ascii=False, default=str))
        except asyncio.CancelledError:
            raise
        except Exception:
            pass  # 连接已断，harness 侧会按失败回填

    def info(self) -> dict:
        return {"status": self.status, "error": self.error, "ws_url": self.ws_url,
                "registered": self.registered, "calls": self.calls,
                "last_call_at": self.last_call_at,
                "note": "该通道工具不参与子代理（harness 限制）"}