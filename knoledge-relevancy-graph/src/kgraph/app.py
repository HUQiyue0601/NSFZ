"""FastAPI 应用：REST 管理接口 + /query 兼容端点 + WS 工具注册。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, Query
from pydantic import BaseModel

from .bridge import FrontendBridgeClient
from .config import settings
from .dispatcher import Dispatcher
from .service import Service
from .storage import JsonStore
from .tools import tool_specs


class AppState:
    def __init__(self, data_dir: Path | None = None):
        self.store = JsonStore(data_dir or settings.data_dir)
        self.service = Service(self.store)
        self.dispatcher = Dispatcher(self.service)
        self.bridge = FrontendBridgeClient(self.dispatcher)


class ImportReq(BaseModel):
    session_id: str
    force_build: bool = False
    push_back: bool = True
    wait: bool = True
    #: 等待建图的秒数上限。省略则用 KG_TOOL_WAIT_BUDGET（45s，为 WS 工具超时留余量）。
    #: REST 调用方不受 harness 60s 工具超时约束，可传更大值（如 600）一次等到建图完成。
    wait_budget: float | None = None


class QueryReq(BaseModel):
    session_id: str
    query: str
    top_k: int = 8
    filters: dict | None = None


class RetrieveReq(BaseModel):
    session_id: str
    origin: str
    mode: str = "learn"
    top_k: int = 8
    filters: dict | None = None


class AnnotateReq(BaseModel):
    session_id: str
    node: str | None = None
    mastery: float | None = None
    review_value: float | None = None
    rarity: float | None = None
    review_count: int | None = None
    increment_review: bool = False
    quality: int | None = None
    note: str | None = None
    items: list[dict] | None = None


def create_app(data_dir: Path | None = None) -> FastAPI:
    state = AppState(data_dir)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if settings.auto_register:
            state.bridge.start()
        yield
        await state.bridge.stop()
        await state.service.aclose()

    app = FastAPI(title="knowledge-relevancy-graph", version="0.1.0", lifespan=lifespan)
    app.state.kg = state

    async def _require(sid: str):
        try:
            return await state.service.require(sid)
        except KeyError:
            raise HTTPException(404, f"会话尚未入库图: {sid}，请先 POST /api/import")

    @app.get("/api/health")
    async def health():
        return {"ok": True, "sessions": list(state.service.graphs),
                "tools": [t["name"] for t in tool_specs(settings.tool_prefix)],
                "bridge": state.bridge.info()}

    @app.get("/api/tools")
    async def tools():
        return {"tools": tool_specs(settings.tool_prefix)}

    @app.post("/api/connect")
    async def connect(wait_ready: float = 3.0):
        """启动 WS 注册。短暂等待连接就绪，避免立即返回 idle 让调用方误判失败。"""
        state.bridge.start()
        deadline = asyncio.get_running_loop().time() + max(0.0, wait_ready)
        while asyncio.get_running_loop().time() < deadline:
            if state.bridge.status in ("connected", "error"):
                break
            await asyncio.sleep(0.05)
        return state.bridge.info()

    @app.post("/api/disconnect")
    async def disconnect():
        await state.bridge.stop()
        return state.bridge.info()

    @app.post("/api/import")
    async def import_session(req: ImportReq):
        r = await state.service.import_session(req.session_id, force_build=req.force_build,
                                               push_back=req.push_back, wait=req.wait,
                                               wait_budget=req.wait_budget)
        if r.get("error"):
            raise HTTPException(502, r["error"])
        return r

    @app.put("/api/graphs/{sid}")
    async def push_graph(sid: str, payload: dict = Body(...)):
        r = await state.service.accept_push(sid, payload)
        if r.get("error"):
            raise HTTPException(422, r["error"])
        return r

    @app.get("/api/graphs/{sid}")
    async def get_graph(sid: str):
        g = await _require(sid)
        return g.to_contract()

    @app.delete("/api/graphs/{sid}")
    async def delete_graph(sid: str):
        return {"deleted": await state.service.drop(sid)}

    @app.get("/api/sessions/{sid}/chapters")
    async def chapters(sid: str):
        await _require(sid)
        return await state.service.list_chapters(sid)

    @app.get("/api/sessions/{sid}/nodes")
    async def nodes(sid: str, chapter: int | None = None, mastery_min: float | None = None,
                    mastery_max: float | None = None, unannotated_only: bool = False,
                    review_value_min: float | None = None, rarity_min: float | None = None,
                    due_only: bool = False, sort_by: str = "chapter",
                    limit: int = 100, offset: int = 0,
                    node_types: list[str] | None = Query(default=None)):
        await _require(sid)
        return await state.service.list_nodes(
            sid, chapter=chapter, node_types=node_types,
            mastery_min=mastery_min, mastery_max=mastery_max,
            unannotated_only=unannotated_only, review_value_min=review_value_min,
            rarity_min=rarity_min, due_only=due_only, sort_by=sort_by,
            limit=limit, offset=offset)

    @app.get("/api/sessions/{sid}/nodes/{ref:path}")
    async def node_detail(sid: str, ref: str):
        """ref 可为 id 或 label。用 :path 转换器让含 `/` 的 label（如 TCP/IP）可达；
        普通 {ref} 会在斜杠处截断路由，导致文档承诺的"按 label 查"对这类节点失效。
        """
        await _require(sid)
        # 不再 unquote：ASGI 服务器已对 path 解码一次，二次解码会让含 `%XX`
        # 字面量的 label（如讲 URL 编码的书）不可达。:path 转换器本身已足够。
        r = await state.service.get_node(sid, ref)
        if r.get("error"):
            raise HTTPException(404, r["error"])
        return r

    @app.post("/api/annotate")
    async def annotate(req: AnnotateReq):
        await _require(req.session_id)
        if req.items:
            return await state.service.annotate_bulk(req.session_id, req.items)
        if not req.node:
            raise HTTPException(422, "node 或 items 至少提供其一")
        r = await state.service.annotate(
            req.session_id, req.node, mastery=req.mastery, review_value=req.review_value,
            rarity=req.rarity, review_count=req.review_count, quality=req.quality,
            note=req.note, increment_review=req.increment_review)
        if r.get("error"):
            raise HTTPException(404, r["error"])
        return r

    @app.post("/api/retrieve")
    async def retrieve(req: RetrieveReq):
        await _require(req.session_id)
        r = await state.service.retrieve(req.session_id, req.origin, req.mode,
                                         req.top_k, req.filters)
        if r.get("error"):
            raise HTTPException(422, r["error"])
        return r

    @app.post("/query")
    async def query_compat(req: QueryReq):
        """harness 内置 graph_query 的兼容端点（契约 §2）。"""
        return await state.service.query_compat(req.session_id, req.query,
                                                req.top_k, req.filters)

    @app.post("/api/tools/{name}")
    async def call_tool(name: str, args: dict = Body(default_factory=dict)):
        """直接调用工具（调试用；agent 走 WS 反向调用）。"""
        return await state.dispatcher.call(name, args)

    return app


app = create_app()