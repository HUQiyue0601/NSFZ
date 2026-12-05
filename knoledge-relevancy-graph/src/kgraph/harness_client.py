"""harness HTTP 客户端：拉图/建图/回写/取原文。

防浪费：import 幂等（已有图直接复用，不重复触发 LLM 建图）；
origin+content_hash 识别自己刚推的产物，避免 PUT↔拉取回环。
"""
from __future__ import annotations

import asyncio
import time

import httpx

from .config import settings


class HarnessError(RuntimeError):
    pass


class HarnessClient:
    def __init__(self, base_url: str | None = None, timeout: float | None = None):
        self.base_url = (base_url or settings.harness_url).rstrip("/")
        self.timeout = timeout or settings.harness_timeout
        self._client: httpx.AsyncClient | None = None
        self._toc_cache: dict[str, dict] = {}

    def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=self.timeout, follow_redirects=True)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()

    @staticmethod
    def _decode(r: httpx.Response, what: str) -> dict:
        """响应体必须是 JSON 对象。

        代理错误页（HTML）、空体、数组都会让下游 .get() 裸抛
        AttributeError/JSONDecodeError，绕过调用方的 HarnessError 捕获。
        """
        try:
            data = r.json()
        except (ValueError, UnicodeDecodeError) as e:
            raise HarnessError(f"{what} 响应不是合法 JSON: {r.text[:200]!r}") from e
        if not isinstance(data, dict):
            raise HarnessError(f"{what} 响应应为 JSON 对象，实为 {type(data).__name__}")
        return data

    async def _get(self, path: str, **kw) -> dict:
        try:
            r = await self._http().get(self.base_url + path, **kw)
        except httpx.HTTPError as e:
            # 网络层异常统一包装，否则 ConnectError 会绕过调用方的 HarnessError 捕获
            raise HarnessError(f"GET {path} 连接失败: {type(e).__name__}: {e}") from e
        if r.status_code >= 400:
            raise HarnessError(f"GET {path} → HTTP {r.status_code}: {r.text[:300]}")
        return self._decode(r, f"GET {path}")

    async def _post(self, path: str, json: dict | None = None) -> dict:
        try:
            r = await self._http().post(self.base_url + path, json=json if json is not None else {})
        except httpx.HTTPError as e:
            raise HarnessError(f"POST {path} 连接失败: {type(e).__name__}: {e}") from e
        if r.status_code >= 400:
            raise HarnessError(f"POST {path} → HTTP {r.status_code}: {r.text[:300]}")
        return self._decode(r, f"POST {path}")

    async def health(self) -> dict:
        return await self._get("/api/health")

    async def get_session(self, sid: str) -> dict:
        return await self._get(f"/api/sessions/{sid}")

    async def get_graph(self, sid: str) -> dict:
        return await self._get(f"/api/sessions/{sid}/graph")

    async def put_graph(self, sid: str, payload: dict) -> dict:
        try:
            r = await self._http().put(self.base_url + f"/api/sessions/{sid}/graph", json=payload)
        except httpx.HTTPError as e:
            raise HarnessError(f"PUT graph 连接失败: {type(e).__name__}: {e}") from e
        if r.status_code >= 400:
            raise HarnessError(f"PUT graph → HTTP {r.status_code}: {r.text[:300]}")
        return self._decode(r, "PUT graph")

    async def start_build(self, sid: str, model_id: str | None = None,
                          concurrency: int = 3) -> dict:
        body: dict = {"concurrency": concurrency}
        if model_id:
            body["model_id"] = model_id
        return await self._post(f"/api/sessions/{sid}/graph-build", body)

    async def build_status(self, task_id: str) -> dict:
        return await self._get(f"/api/graph-build/{task_id}")

    async def get_chunk(self, sid: str, chunk_id: str) -> dict:
        return await self._get(f"/api/sessions/{sid}/book/chunks/{chunk_id}")

    async def book_toc(self, sid: str, use_cache: bool = True) -> dict:
        """书籍元信息。按 session_id 缓存以**真正省掉往返**。

        旧实现先 get_session 拿 book_id 再查缓存，命中也已付出一次 HTTP，
        缓存等于死代码。这里改为 session 级缓存；换书时调用方传 use_cache=False
        （或 invalidate_toc）强制刷新。
        """
        if use_cache and sid in self._toc_cache:
            return self._toc_cache[sid]
        info = await self.get_session(sid)
        book = info.get("book")
        # harness 异常响应可能给出非 dict，直接 .get 会抛 AttributeError → 500
        if not isinstance(book, dict):
            book = {}
        # 空 book 不缓存：否则"暂时没书"会被永久记住，之后有书也返回 {}
        if book.get("id"):
            self._toc_cache[sid] = book
        return book

    def invalidate_toc(self, sid: str) -> None:
        self._toc_cache.pop(sid, None)

    async def wait_build(self, task_id: str, timeout: float | None = None,
                         interval: float = 1.0) -> dict:
        # timeout=0 表示"不等"，不能用 `or` 兜底（0 是 falsy 会退回 600s）
        budget = settings.build_timeout if timeout is None else timeout
        if budget <= 0:
            raise HarnessError(f"建图等待预算为 0（task={task_id}）")
        deadline = time.time() + budget
        while time.time() < deadline:
            st = await self.build_status(task_id)
            if st.get("status") != "running":
                return st
            await asyncio.sleep(interval)
        raise HarnessError(f"建图超时（task={task_id}）")

    async def fetch_graph(self, sid: str, *, force_build: bool = False,
                          model_id: str | None = None, concurrency: int = 3,
                          wait: bool = True, wait_budget: float | None = None) -> dict:
        """幂等取图：已有成品直接复用，仅 force 或无图时才发起 LLM 建图。

        返回 {graph, source, build_task?}；source ∈ existing|built|building|running。

        `wait_budget` 限制在**工具调用内**的等待时长（默认 settings.tool_wait_budget）。
        harness 的前端工具超时默认 60s，而建图可能几分钟；超预算就返回 building
        让 agent 稍后重试（import 幂等，不会重复建图），避免结果被 harness 丢弃。
        REST 调用方可传大值或不设限。
        """
        budget = settings.tool_wait_budget if wait_budget is None else wait_budget
        current = await self.get_graph(sid)
        if current.get("status") == "done" and current.get("nodes") and not force_build:
            return {"graph": current, "source": "existing"}
        if current.get("status") == "running" and not force_build:
            tasks = [t for t in (current.get("tasks") or []) if isinstance(t, dict)]
            tid = next((t.get("id") for t in tasks if t.get("id")), None)
            if tid and wait:
                try:
                    st = await self.wait_build(tid, timeout=budget)
                except HarnessError:
                    return {"graph": None, "source": "building",
                            "build_task": {"id": tid, "status": "running"}}
                # 已失败/已取消必须报错，不能落到下面报"仍在进行"：
                # 否则 agent 会一直等或重试，重试又触发全量建图烧额度。
                if st.get("status") in ("error", "cancelled"):
                    raise HarnessError(
                        f"建图{st.get('status')}: {st.get('error') or '未给出原因'}")
                if st.get("status") == "done":
                    fresh = await self.get_graph(sid)
                    if fresh.get("status") == "done" and fresh.get("nodes"):
                        return {"graph": fresh, "source": "built", "build_task": st}
                    raise HarnessError("建图标记完成但图为空（可能全章抽取失败），请检查模型配置")
            return {"graph": None, "source": "running", "tasks": tasks}
        task = await self.start_build(sid, model_id, concurrency)
        if not wait:
            return {"graph": None, "source": "building", "build_task": task}
        tid = task.get("id")
        if not tid:
            raise HarnessError(f"建图任务未返回 id: {str(task)[:200]}")
        try:
            st = await self.wait_build(tid, timeout=budget)
        except HarnessError:
            # 超预算不是失败：任务仍在跑，agent 稍后再调 import 即可（幂等）
            return {"graph": None, "source": "building", "build_task": task}
        if st.get("status") != "done":
            raise HarnessError(f"建图未成功: {st.get('status')} {st.get('error', '')}")
        fresh = await self.get_graph(sid)
        if fresh.get("status") != "done" or not fresh.get("nodes"):
            raise HarnessError("建图标记完成但图为空（可能全章抽取失败），请检查模型配置")
        return {"graph": fresh, "source": "built", "build_task": st}