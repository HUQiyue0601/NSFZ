"""会话事件总线：SSE 订阅 + 历史回放。"""
from __future__ import annotations

import asyncio
import itertools
import time
from typing import AsyncIterator


class EventBus:
    def __init__(self, history_limit: int = 2000):
        self._seq = itertools.count(1)
        self._history: list[dict] = []
        self._limit = history_limit
        self._subscribers: set[asyncio.Queue] = set()

    def publish(self, type_: str, data: dict | None = None) -> dict:
        evt = {"id": next(self._seq), "type": type_, "ts": time.time(), "data": data or {}}
        self._history.append(evt)
        if len(self._history) > self._limit:
            del self._history[: len(self._history) - self._limit]
        for q in list(self._subscribers):
            try:
                q.put_nowait(evt)
            except asyncio.QueueFull:
                pass
        return evt

    def history(self, after_id: int = 0) -> list[dict]:
        return [e for e in self._history if e["id"] > after_id]

    async def subscribe(self, after_id: int = 0) -> AsyncIterator[dict]:
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        # 先注册再取历史快照：避免回放与实时推送之间的竞态丢事件/重复
        # （重复由消费端按 id 去重；这里保证注册后发布的事件必进队列）
        self._subscribers.add(q)
        try:
            snapshot = self.history(after_id)
            last_yielded = after_id
            for evt in snapshot:
                if evt["id"] > last_yielded:
                    last_yielded = evt["id"]
                    yield evt
            while True:
                evt = await q.get()
                if evt["id"] <= last_yielded:
                    continue
                last_yielded = evt["id"]
                yield evt
        finally:
            self._subscribers.discard(q)