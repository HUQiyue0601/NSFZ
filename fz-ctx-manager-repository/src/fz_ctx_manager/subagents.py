"""异步子代理：独立上下文、共享会话书库；派发/查询/取消工具 + 结果回报主会话。"""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field

from .config import settings
from .models import ModelRegistry
from .sessions import SessionManager
from .tokens import messages_tokens
from .tools import Tool, ToolContext, ToolRegistry

SUBAGENT_SYSTEM = """你是一个异步工作的子代理，为知识讲解主 agent 完成派发的任务。
你可以读取会话书籍（read_book）、联网搜集资料。专注完成任务本身，输出结构化的结果报告：
结论要点、依据（书片段id/URL）、未尽事项。不要向用户提问——你没有对话对象。"""


@dataclass
class SubagentRun:
    id: str
    session_id: str
    task: str
    model_id: str
    status: str = "running"  # running | done | error | cancelled
    created_at: float = field(default_factory=time.time)
    result: str = ""
    error: str = ""
    steps: int = 0
    _task: asyncio.Task | None = field(default=None, repr=False)

    def meta(self) -> dict:
        return {"id": self.id, "session_id": self.session_id, "task": self.task,
                "model_id": self.model_id, "status": self.status,
                "created_at": self.created_at, "steps": self.steps,
                "result": self.result if self.status == "done" else "",
                "error": self.error}


class SubagentManager:
    def __init__(self, models: ModelRegistry, sessions: SessionManager, registry: ToolRegistry):
        self.models = models
        self.sessions = sessions
        self.registry = registry
        self.runs: dict[str, SubagentRun] = {}

    def spawn(self, session_id: str, task: str, model_id: str | None = None) -> SubagentRun:
        s = self.sessions.get(session_id)
        mid = model_id or s.model_id or self.models.first_id()
        if mid is None:
            raise RuntimeError("没有可用模型配置")
        self.models.get(mid)  # 校验模型存在（未知 id 立即报错而非后台失败）
        run = SubagentRun(id=f"sub-{uuid.uuid4().hex[:8]}", session_id=session_id,
                          task=task, model_id=mid)
        self.runs[run.id] = run
        run._task = asyncio.create_task(self._execute(run))
        s.bus.publish("subagent.started", {"subagent_id": run.id, "task": task, "model_id": mid})
        return run

    async def _execute(self, run: SubagentRun) -> None:
        try:
            s = self.sessions.get(run.session_id)
        except KeyError:
            run.status = "error"
            run.error = "会话已删除"
            return
        book = self.sessions.get_book(run.session_id)
        sys_text = SUBAGENT_SYSTEM
        if book:
            sys_text += f"\n\n当前书籍：《{book.title}》。目录：\n{book.toc()}"
        messages: list[dict] = [
            {"role": "system", "content": sys_text},
            {"role": "user", "content": run.task},
        ]
        ctx = ToolContext(session_id=run.session_id, subagent_id=run.id)
        tools = self.registry.schemas(include_frontend=False, for_subagent=True)
        try:
            for step in range(settings.max_agent_steps):
                if s.deleted:
                    run.status = "cancelled"
                    return
                run.steps = step + 1
                # 子代理自身的简易预算控制：超窗时截断早期工具结果（幂等，不重复追加标记）
                cfg = self.models.get(run.model_id)
                if messages_tokens(messages) > cfg.context_window * 0.8:
                    for m in messages[2:]:
                        if (m.get("role") == "tool" and isinstance(m.get("content"), str)
                                and not m["content"].endswith("…[截断]")):
                            m["content"] = m["content"][:1500] + "…[截断]"
                resp = await self.models.chat(run.model_id, messages, tools=tools or None)
                msg = {"role": "assistant", "content": resp["content"]}
                # 思考模式回传契约：带 tools 的历史必须保留 reasoning_content，
                # 空串也保留字段（与主循环一致，避免严格端点 400）
                msg["reasoning_content"] = resp.get("reasoning_content") or ""
                if resp.get("tool_calls"):
                    msg["tool_calls"] = resp["tool_calls"]
                messages.append(msg)
                s.bus.publish("subagent.step", {"subagent_id": run.id, "step": run.steps,
                                                "tool_calls": [tc["function"]["name"]
                                                               for tc in resp.get("tool_calls") or []]})
                if not resp.get("tool_calls"):
                    run.status = "done"
                    run.result = resp["content"]
                    if resp.get("finish_reason") == "length":
                        run.result += ("\n[输出达到 max_tokens 上限，内容可能被截断；"
                                       "思考模型请增大 max_output_tokens 或关闭思考]")
                    break
                results = await asyncio.gather(*[
                    self.registry.call(tc["function"]["name"], tc["function"]["arguments"], ctx)
                    for tc in resp["tool_calls"]
                ])
                for tc, out in zip(resp["tool_calls"], results):
                    messages.append({"role": "tool", "tool_call_id": tc["id"],
                                     "name": tc["function"]["name"], "content": out})
            else:
                run.status = "done"
                run.result = (messages[-1].get("content") or "") + "\n[达到步数上限，任务可能未完全完成]"
        except asyncio.CancelledError:
            run.status = "cancelled"
            s.bus.publish("subagent.cancelled", {"subagent_id": run.id})
            raise
        except Exception as e:
            run.status = "error"
            run.error = str(e)
        if run.status in ("done", "error") and not s.deleted:
            s.pending_subagent_results.append({
                "subagent_id": run.id, "task": run.task,
                "result": run.result or f"[失败] {run.error}",
            })
            await self.sessions.persist(s)
            s.bus.publish("subagent.finished", {"subagent_id": run.id, "status": run.status,
                                                "result_preview": (run.result or run.error)[:300]})

    def cancel(self, run_id: str) -> bool:
        run = self.runs.get(run_id)
        if run is None or run.status != "running" or run._task is None:
            return False
        run._task.cancel()
        return True

    def register_tools(self) -> None:
        async def spawn_tool(args: dict, ctx: ToolContext):
            if ctx.subagent_id:
                return {"error": "子代理不能再派发子代理"}
            task = args.get("task", "")
            if not isinstance(task, str) or not task.strip():
                return {"error": "task 必填且不能为空"}
            try:
                run = self.spawn(ctx.session_id, task, args.get("model_id"))
            except Exception as e:
                return {"error": str(e)}
            return {"subagent_id": run.id, "status": run.status,
                    "note": "已异步启动；完成后结果会自动出现在后续对话中，也可用 get_subagent_result 查询"}

        self.registry.register(Tool(
            name="spawn_subagent",
            description="派发异步子代理完成大块工作（整章总结/批量搜集等）。可指定不同 model_id 并发运行。立即返回 id，不阻塞对话。",
            parameters={"type": "object", "properties": {
                "task": {"type": "string", "description": "完整自足的任务描述"},
                "model_id": {"type": "string", "description": "可选，使用的模型配置 id"},
            }, "required": ["task"]},
            handler=spawn_tool,
            allowed_for_subagents=False,
        ))

        async def get_result(args: dict, ctx: ToolContext):
            rid = args.get("subagent_id", "")
            if not rid:
                return {"subagents": [r.meta() for r in self.runs.values()
                                      if r.session_id == ctx.session_id]}
            run = self.runs.get(rid)
            if run is None or run.session_id != ctx.session_id:
                return {"error": f"子代理不存在: {rid}",
                        "known": [r.meta() for r in self.runs.values()
                                  if r.session_id == ctx.session_id]}
            return run.meta()

        self.registry.register(Tool(
            name="get_subagent_result",
            description="查询子代理状态与结果。不传 subagent_id 则列出本会话全部子代理。",
            parameters={"type": "object", "properties": {"subagent_id": {"type": "string"}}},
            handler=get_result,
            allowed_for_subagents=False,
        ))

        async def cancel_tool(args: dict, ctx: ToolContext):
            rid = args.get("subagent_id", "")
            run = self.runs.get(rid)
            if run is None or run.session_id != ctx.session_id:
                return {"cancelled": False, "error": f"子代理不存在: {rid}"}
            ok = self.cancel(rid)
            return {"cancelled": ok}

        self.registry.register(Tool(
            name="cancel_subagent",
            description="取消运行中的子代理。",
            parameters={"type": "object", "properties": {
                "subagent_id": {"type": "string"},
            }, "required": ["subagent_id"]},
            handler=cancel_tool,
            allowed_for_subagents=False,
        ))