"""FastAPI 应用装配：REST + SSE + WS。接口说明见 docs/接口文档.md。"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, UploadFile, File, WebSocket, Request, Body
from fastapi.responses import StreamingResponse, FileResponse
from pydantic import BaseModel, Field

from .agent import AgentRunner
from .books import parse_book, UnsupportedBookError
from .builtin_tools import register_builtin_tools
from .config import settings
from .context import ContextManager
from .frontend_bridge import FrontendBridge
from .graph_builder import GraphBuilder
from .mcp_manager import MCPManager, MCPServerConfig
from .models import ModelConfig, ModelRegistry, ModelError
from .sessions import SessionManager
from .storage import JsonStore
from .subagents import SubagentManager
from .tools import ToolRegistry


class AppState:
    def __init__(self, data_dir: Path | None = None):
        self.store = JsonStore(data_dir or settings.data_dir)
        self.models = ModelRegistry(self.store)
        self.sessions = SessionManager(self.store)
        self.registry = ToolRegistry()
        self.context = ContextManager(self.models, self.sessions)
        self.agent = AgentRunner(self.models, self.sessions, self.context, self.registry)
        self.bridge = FrontendBridge(self.registry)
        self.subagents = SubagentManager(self.models, self.sessions, self.registry)
        self.mcp = MCPManager(self.store, self.registry)
        self.graph = GraphBuilder(self.models, self.sessions)
        self.bg_tasks: set[asyncio.Task] = set()

    async def init(self) -> None:
        await self.models.init()
        await self.sessions.init()
        register_builtin_tools(self.registry, self.sessions)
        self.subagents.register_tools()
        await self.mcp.init()

    async def aclose(self) -> None:
        await self.mcp.aclose()
        tasks = list(self.bg_tasks)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        # 子代理/建图任务不在 bg_tasks 中，也需取消并等待收尾
        extra = [r._task for r in self.subagents.runs.values()
                 if r._task and not r._task.done()]
        extra += [t._task for t in self.graph.tasks.values()
                  if t._task and not t._task.done()]
        for t in extra:
            t.cancel()
        if extra:
            await asyncio.gather(*extra, return_exceptions=True)
        await self.models.aclose()

    def spawn_bg(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self.bg_tasks.add(task)
        task.add_done_callback(self.bg_tasks.discard)
        return task


# ---------- 请求模型 ----------

class CreateSessionReq(BaseModel):
    title: str
    model_id: str | None = None


class ModelConfigReq(BaseModel):
    id: str
    name: str
    base_url: str
    api_key: str = ""
    context_window: int = 1048576
    max_output_tokens: int = 262144
    supports_vision: bool = True
    temperature: float | None = None
    extra_headers: dict[str, str] = Field(default_factory=dict)
    thinking: bool | None = None  # 思考模式开关；None=服务端默认
    reasoning_effort: str | None = None
    extra_body: dict = Field(default_factory=dict)


class MessageReq(BaseModel):
    content: str | list  # str 或多模态 parts [{type:text|image_url,...}]
    context_blocks: list[dict] = Field(default_factory=list)
    model_id: str | None = None


class MCPServerReq(BaseModel):
    name: str
    transport: str  # http | stdio
    url: str = ""
    command: str = ""
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None
    tool_timeout: float = 300.0


class GraphBuildReq(BaseModel):
    model_id: str | None = None
    concurrency: int = 3


class SpawnSubagentReq(BaseModel):
    task: str
    model_id: str | None = None


def create_app(data_dir: Path | None = None) -> FastAPI:
    state = AppState(data_dir)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await state.init()
        yield
        await state.aclose()

    # telemetry 显式关闭：fastapi 0.165.1 的原生遥测与 opentelemetry-api 1.46 的
    # get_logger 签名不兼容（位置参数变更），未配置 SDK 时也会误判 enabled 导致每个请求 500。
    app = FastAPI(title="fz-ctx-manager harness", version="0.1.0", lifespan=lifespan,
                  telemetry={"tracing": False, "metrics": False, "logs": False})
    app.state.fz = state

    def _session(sid: str):
        try:
            return state.sessions.get(sid)
        except KeyError:
            raise HTTPException(404, f"会话不存在: {sid}")

    # ---------- 健康 ----------
    @app.get("/api/health")
    async def health():
        return {"ok": True, "models": len(state.models.list()),
                "sessions": len(state.sessions.sessions),
                "tools": [t["function"]["name"] for t in state.registry.schemas()],
                "frontend": state.bridge.status()}

    # ---------- 模型配置 ----------
    @app.get("/api/models")
    async def list_models():
        return [m.public_dict() for m in state.models.list()]

    @app.post("/api/models")
    async def add_model(req: ModelConfigReq):
        cfg = ModelConfig(**req.model_dump())
        await state.models.add(cfg)
        return cfg.public_dict()

    @app.delete("/api/models/{model_id}")
    async def delete_model(model_id: str):
        if not await state.models.remove(model_id):
            raise HTTPException(404, "模型配置不存在")
        return {"deleted": True}

    # ---------- 会话 ----------
    @app.get("/api/sessions")
    async def list_sessions():
        return [s.meta() for s in state.sessions.sessions.values()]

    @app.post("/api/sessions")
    async def create_session(req: CreateSessionReq):
        s = await state.sessions.create(req.title, req.model_id)
        return s.meta()

    @app.get("/api/sessions/{sid}")
    async def get_session(sid: str):
        s = _session(sid)
        book = state.sessions.get_book(sid)
        return {**s.meta(), "summary": s.summary,
                "book": {"id": book.id, "title": book.title, "format": book.format,
                         "toc": book.toc()} if book else None,
                "running": state.agent.is_running(sid)}

    @app.delete("/api/sessions/{sid}")
    async def delete_session(sid: str):
        _session(sid)
        if state.agent.is_running(sid):
            raise HTTPException(409, "会话正在对话中，请等待 run.done 后再删除")
        # 先取消该会话在跑的建图并清理任务，避免删后旧任务仍跑完/句柄泄漏
        for t in list(state.graph.tasks.values()):
            if t.session_id == sid:
                if t.status == "running":
                    state.graph.cancel(t.id, reason="会话已删除，建图作废")
                state.graph.tasks.pop(t.id, None)
        await state.sessions.delete(sid)
        return {"deleted": True}

    @app.get("/api/sessions/{sid}/messages")
    async def get_messages(sid: str, offset: int = 0, limit: int = 200):
        s = _session(sid)
        return {"total": len(s.messages), "messages": s.messages[offset:offset + limit]}

    # ---------- 书籍 ----------
    @app.post("/api/sessions/{sid}/book")
    async def upload_book(sid: str, file: UploadFile = File(...)):
        s = _session(sid)
        if state.agent.is_running(sid):
            raise HTTPException(409, "会话正在对话中，请等待 run.done 后再替换书籍")
        data = await file.read()
        asset_dir = state.store.root / "assets"
        try:
            book, assets = await asyncio.to_thread(parse_book, data, file.filename or "book.txt", asset_dir)
        except UnsupportedBookError as e:
            raise HTTPException(422, str(e))
        except Exception as e:
            raise HTTPException(422, f"解析失败: {e}")
        old_book_id = s.book_id
        await state.sessions.attach_book(sid, book)
        # 换书时主动取消该会话仍在跑的建图：仅靠 _execute 的换书检查会有窗口，
        # 且旧任务跑完仍可能覆盖落盘。取消后其结果不会写入。
        if old_book_id and old_book_id != book.id:
            for t in list(state.graph.tasks.values()):
                if t.session_id == sid and t.status == "running":
                    state.graph.cancel(t.id, reason="会话已换书，旧书建图作废")
        # 替换书后清理旧书（无其他会话引用时）
        if old_book_id and old_book_id != book.id:
            in_use = any(x.book_id == old_book_id for x in state.sessions.sessions.values())
            if not in_use:
                state.sessions.books.pop(old_book_id, None)
                await state.store.delete(f"book-{old_book_id}")
        return {"book_id": book.id, "title": book.title, "format": book.format,
                "chapters": len(book.chapters), "chunks": len(book.chunks),
                "assets": len(assets), "toc": book.toc()}

    @app.get("/api/sessions/{sid}/book/chunks/{chunk_id}")
    async def get_chunk(sid: str, chunk_id: str):
        _session(sid)
        book = state.sessions.get_book(sid)
        if book is None or chunk_id not in book.chunks:
            raise HTTPException(404, "片段不存在")
        ch = book.chunks[chunk_id]
        return {"chunk_id": ch.id, "chapter": ch.chapter, "page": ch.page,
                "text": ch.text, "images": ch.images}

    @app.get("/api/assets/{name}")
    async def get_asset(name: str):
        # 只允许 assets 目录内的直接文件名：拒绝分隔符/..，防路径穿越（含 Windows 反斜杠）
        if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
            raise HTTPException(404, "资产不存在")
        assets_root = (state.store.root / "assets").resolve()
        p = (assets_root / name).resolve()
        if p.parent != assets_root or not p.is_file():
            raise HTTPException(404, "资产不存在")
        return FileResponse(p)

    # ---------- 对话 ----------
    @app.post("/api/sessions/{sid}/messages")
    async def post_message(sid: str, req: MessageReq):
        s = _session(sid)
        if state.agent.is_running(sid):
            raise HTTPException(409, "本会话已有进行中的对话，请等待 run.done 或订阅事件流")
        mid = req.model_id or s.model_id or state.models.first_id()
        if mid is None:
            raise HTTPException(400, "没有可用模型配置，请先 POST /api/models")
        try:
            state.models.get(mid)
        except ModelError as e:
            raise HTTPException(400, str(e))
        # 多模态 parts 基本校验：拒绝非法结构，避免原样转发给模型产生难解错误
        if isinstance(req.content, list):
            for part in req.content:
                if not isinstance(part, dict) or part.get("type") not in ("text", "image_url"):
                    raise HTTPException(422, "content 数组元素必须是 {type:text|image_url,...}")
                if part["type"] == "text" and not isinstance(part.get("text"), str):
                    raise HTTPException(422, "text part 需要字符串 text 字段")
                if part["type"] == "image_url":
                    url = (part.get("image_url") or {}).get("url") if isinstance(part.get("image_url"), dict) else None
                    if not isinstance(url, str) or not url:
                        raise HTTPException(422, "image_url part 需要 image_url.url 字符串")

        async def _run():
            try:
                await state.agent.run_turn(s, req.content, req.context_blocks, mid)
            except Exception:
                pass  # 错误已经由 bus 发布

        state.spawn_bg(_run())
        return {"accepted": True, "model_id": mid, "events_url": f"/api/sessions/{sid}/events"}

    @app.get("/api/sessions/{sid}/events")
    async def session_events(sid: str, request: Request, after_id: int = 0):
        s = _session(sid)

        async def gen():
            last_id = after_id
            # 立刻发一个注释帧，让响应头立即 flush。事件历史为空时（EventBus 不落盘，
            # fz 重启后所有会话的 bus 都是全新的）响应体是零字节，开发期的 Vite 代理
            # 不会转发响应头，前端订阅永远拿不到 200。注释帧不影响消费端
            # （SSE 规定 `:` 开头的行是注释，board 的 parseFrame 已跳过）。
            yield ": ping\n\n"
            async for evt in s.bus.subscribe(after_id):
                if await request.is_disconnected():
                    break
                # subscribe 先回放历史再接实时队列，边界处可能重复；按 id 单调去重
                if evt["id"] <= last_id:
                    continue
                last_id = evt["id"]
                yield f"id: {evt['id']}\nevent: {evt['type']}\ndata: {json.dumps(evt, ensure_ascii=False)}\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/sessions/{sid}/compress")
    async def compress(sid: str):
        s = _session(sid)
        if state.agent.is_running(sid):
            raise HTTPException(409, "会话正在对话中，压缩由运行循环自动处理")
        mid = s.model_id or state.models.first_id()
        if mid is None:
            raise HTTPException(400, "没有可用模型配置")
        try:
            state.models.get(mid)
        except ModelError as e:
            raise HTTPException(400, str(e))
        compressed = await state.context.maybe_compress(s, mid)
        return {"compressed": compressed, "has_summary": bool(s.summary)}

    # ---------- 前端工具 WS ----------
    @app.websocket("/ws/frontend")
    async def frontend_ws(ws: WebSocket):
        await state.bridge.handle(ws)

    @app.get("/api/frontend/status")
    async def frontend_status():
        return state.bridge.status()

    # ---------- MCP ----------
    @app.get("/api/mcp")
    async def mcp_status():
        return state.mcp.status()

    @app.post("/api/mcp")
    async def mcp_add(req: MCPServerReq):
        if req.transport not in ("http", "stdio"):
            raise HTTPException(400, "transport 必须是 http 或 stdio")
        if req.transport == "http" and not req.url:
            raise HTTPException(400, "http 传输需要 url")
        if req.transport == "stdio" and not req.command:
            raise HTTPException(400, "stdio 传输需要 command")
        cfg = MCPServerConfig(**req.model_dump())
        return await state.mcp.add(cfg)

    @app.delete("/api/mcp/{name}")
    async def mcp_remove(name: str):
        if not await state.mcp.remove(name):
            raise HTTPException(404, "MCP server 不存在")
        return {"deleted": True}

    # ---------- 子代理 ----------
    @app.get("/api/sessions/{sid}/subagents")
    async def list_subagents(sid: str):
        _session(sid)
        return [r.meta() for r in state.subagents.runs.values() if r.session_id == sid]

    @app.post("/api/sessions/{sid}/subagents")
    async def spawn_subagent(sid: str, req: SpawnSubagentReq):
        _session(sid)
        try:
            run = state.subagents.spawn(sid, req.task, req.model_id)
        except (RuntimeError, ModelError) as e:
            raise HTTPException(400, str(e))
        return run.meta()

    @app.get("/api/subagents/{run_id}")
    async def get_subagent(run_id: str):
        run = state.subagents.runs.get(run_id)
        if run is None:
            raise HTTPException(404, "子代理不存在")
        return run.meta()

    @app.delete("/api/subagents/{run_id}")
    async def cancel_subagent(run_id: str):
        if not state.subagents.cancel(run_id):
            raise HTTPException(409, "子代理不存在或已结束")
        return {"cancelled": True}

    # ---------- 建图 ----------
    @app.post("/api/sessions/{sid}/graph-build")
    async def graph_build(sid: str, req: GraphBuildReq):
        _session(sid)
        try:
            task = state.graph.start(sid, req.model_id, req.concurrency)
        except (RuntimeError, ModelError) as e:
            raise HTTPException(400, str(e))
        return task.meta()

    @app.get("/api/graph-build/{task_id}")
    async def graph_build_status(task_id: str):
        t = state.graph.tasks.get(task_id)
        if t is None:
            raise HTTPException(404, "建图任务不存在")
        return t.meta()

    @app.delete("/api/graph-build/{task_id}")
    async def graph_build_cancel(task_id: str):
        if not state.graph.cancel(task_id):
            raise HTTPException(409, "任务不存在或已结束")
        return {"cancelled": True}

    @app.get("/api/sessions/{sid}/graph")
    async def get_graph(sid: str):
        _session(sid)
        result = await state.graph.latest_result(sid)
        if result is None:
            running = [t.meta() for t in state.graph.tasks.values()
                       if t.session_id == sid and t.status == "running"]
            return {"status": "running" if running else "none", "tasks": running}
        return result

    @app.put("/api/sessions/{sid}/graph")
    async def put_graph(sid: str, payload: dict = Body(...)):
        # 外部图程序回写成品图：校验+档位归一后覆盖同一份落盘，标记 origin=external。
        _session(sid)
        try:
            result = await state.graph.put_external(sid, payload)
        except ValueError as e:
            raise HTTPException(422, str(e))
        return {"ok": True, "origin": "external", "content_hash": result["content_hash"],
                "nodes": len(result["nodes"]), "edges": len(result["edges"])}

    return app


app = create_app()


def main() -> None:
    import uvicorn

    uvicorn.run("fz_ctx_manager.app:app", host=settings.host, port=settings.port, reload=False)