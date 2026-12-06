"""主 Agent 循环：模型 ↔ 工具，SSE 事件流；每会话串行运行锁。"""
from __future__ import annotations

import asyncio
import json
import uuid

from .config import settings
from .context import ContextManager
from .models import ModelRegistry
from .sessions import Session, SessionManager
from .tools import ToolContext, ToolRegistry


class AgentRunner:
    def __init__(self, models: ModelRegistry, sessions: SessionManager,
                 context: ContextManager, registry: ToolRegistry):
        self.models = models
        self.sessions = sessions
        self.context = context
        self.registry = registry
        self._locks: dict[str, asyncio.Lock] = {}
        self._running: dict[str, str] = {}  # session_id -> run_id

    def _lock(self, sid: str) -> asyncio.Lock:
        if sid not in self._locks:
            self._locks[sid] = asyncio.Lock()
        return self._locks[sid]

    def is_running(self, sid: str) -> bool:
        return sid in self._running

    async def run_turn(self, s: Session, user_content: str | list,
                       context_blocks: list[dict] | None = None,
                       model_id: str | None = None) -> str:
        """执行一轮完整对话（含工具循环），返回 run_id。调用方应在后台任务中 await。"""
        mid = model_id or s.model_id or self.models.first_id()
        if mid is None:
            raise RuntimeError("没有可用模型配置，请先 POST /api/models")
        run_id = f"run-{uuid.uuid4().hex[:8]}"
        async with self._lock(s.id):
            self._running[s.id] = run_id
            s.bus.publish("run.started", {"run_id": run_id, "model_id": mid})
            try:
                await self._run(s, run_id, mid, user_content, context_blocks)
            except asyncio.CancelledError:
                s.bus.publish("error", {"run_id": run_id, "message": "运行被取消"})
                raise
            except Exception as e:
                s.bus.publish("error", {"run_id": run_id, "message": str(e)})
                raise
            finally:
                self._running.pop(s.id, None)
                s.bus.publish("run.done", {"run_id": run_id})
        return run_id

    async def _run(self, s: Session, run_id: str, mid: str,
                   user_content: str | list, context_blocks: list[dict] | None) -> None:
        # 压缩检查（基于历史）
        await self.context.maybe_compress(s, mid)
        messages = self.context.build_messages(s, user_content, context_blocks)
        # 记录用户消息（含注入材料，保持历史连续）
        await self.sessions.append_message(s, messages[-1])
        # 消费已注入的子代理结果
        if s.pending_subagent_results:
            s.pending_subagent_results = []
            await self.sessions.persist(s)
        ctx = ToolContext(session_id=s.id)
        tools = self.registry.schemas()
        for step in range(settings.max_agent_steps):
            if s.deleted:
                return
            final_msg: dict | None = None
            async for evt in self.models.chat_stream(mid, messages, tools=tools or None):
                if evt["type"] == "delta":
                    s.bus.publish("message.delta", {"run_id": run_id, "text": evt["text"]})
                elif evt["type"] == "reasoning_delta":
                    s.bus.publish("reasoning.delta", {"run_id": run_id, "text": evt["text"]})
                elif evt["type"] == "final":
                    final_msg = evt["message"]
            assert final_msg is not None
            msg: dict = {"role": "assistant", "content": final_msg["content"]}
            # 思考模式契约：带 tools 的请求必须回传全部历史 reasoning_content，
            # 即使本轮未调工具、即使为空串也保留字段，避免严格端点 400
            # （非思考模型服务端不返回该字段 → chat_stream 聚合为 ""，同样保留）。
            msg["reasoning_content"] = final_msg.get("reasoning_content") or ""
            if final_msg.get("tool_calls"):
                msg["tool_calls"] = final_msg["tool_calls"]
            messages.append(msg)
            await self.sessions.append_message(s, msg)
            if not final_msg.get("tool_calls"):
                truncated = final_msg.get("finish_reason") == "length"
                if truncated:
                    # 输出预算被吃光（思考模型常见：reasoning 占满 max_tokens）：
                    # 明确告知而非静默空回复
                    s.bus.publish("message.truncated", {
                        "run_id": run_id,
                        "reason": "finish_reason=length",
                        "content_preview": final_msg["content"][:200],
                        "hint": "输出达到 max_tokens 上限；思考模型请增大 max_output_tokens 或关闭思考",
                    })
                s.bus.publish("message.completed", {"run_id": run_id, "content": final_msg["content"],
                                                    "truncated": truncated})
                return
            calls = final_msg["tool_calls"]
            for tc in calls:
                s.bus.publish("tool.call", {"run_id": run_id, "name": tc["function"]["name"],
                                            "arguments": tc["function"]["arguments"],
                                            "tool_call_id": tc["id"]})
            try:
                outputs = await asyncio.gather(*[
                    self.registry.call(tc["function"]["name"], tc["function"]["arguments"], ctx)
                    for tc in calls
                ])
            except asyncio.CancelledError:
                # 取消时为未回填的调用补错误 tool 消息，保持历史配对完整（重启后可续）
                for tc in calls:
                    tool_msg = {"role": "tool", "tool_call_id": tc["id"],
                                "name": tc["function"]["name"],
                                "content": json.dumps({"error": "运行被取消"}, ensure_ascii=False)}
                    messages.append(tool_msg)
                    await self.sessions.append_message(s, tool_msg)
                raise
            for tc, out in zip(calls, outputs):
                tool_msg = {"role": "tool", "tool_call_id": tc["id"],
                            "name": tc["function"]["name"], "content": out}
                messages.append(tool_msg)
                await self.sessions.append_message(s, tool_msg)
                s.bus.publish("tool.result", {"run_id": run_id, "tool_call_id": tc["id"],
                                              "name": tc["function"]["name"],
                                              "result_preview": out[:500]})
            # 工具循环中再次检查压缩（长工具结果可能撑爆）
            if await self.context.maybe_compress(s, mid):
                # 重建：system+摘要+历史（build_messages 会附加空 user，去掉）。
                # 压缩切点保证不破坏 assistant(tool_calls)/tool 配对，且本轮
                # user（含注入材料）在 recent 中保留，故中间态不丢失。
                messages = self.context.build_messages(s, "", None)[:-1]
        s.bus.publish("error", {"run_id": run_id, "message": "达到最大工具步数上限"})