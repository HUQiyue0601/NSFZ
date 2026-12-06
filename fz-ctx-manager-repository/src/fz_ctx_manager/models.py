"""模型注册与 OpenAI 兼容调用。多套配置、并发安全、流式/非流式、多模态。"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field, asdict
from typing import Any, AsyncIterator

import httpx

from .config import settings
from .storage import JsonStore


@dataclass
class ModelConfig:
    id: str
    name: str  # 实际请求的 model 名
    base_url: str
    api_key: str = ""
    context_window: int = 1048576
    max_output_tokens: int = 262144
    supports_vision: bool = True
    temperature: float | None = None
    extra_headers: dict[str, str] = field(default_factory=dict)
    # 思考模式开关（DeepSeek 等）：None=不传（服务端默认），True/False=显式 enabled/disabled。
    # 聊天路径用此值；建图/压缩等结构化任务强制关思考（见调用方 thinking=False）。
    thinking: bool | None = None
    # 思考强度（可选）：low/high/max 等，随请求透传 reasoning_effort
    reasoning_effort: str | None = None
    # 其余请求体字段透传（如 top_p、厂商私有参数）；与显式字段冲突时以显式字段为准
    extra_body: dict[str, Any] = field(default_factory=dict)

    def public_dict(self) -> dict:
        d = asdict(self)
        d["api_key"] = "***" if self.api_key else ""
        return d


class ModelError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class ModelRegistry:
    def __init__(self, store: JsonStore):
        self.store = store
        self._configs: dict[str, ModelConfig] = {}
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=15.0))

    async def init(self) -> None:
        raw = await self.store.load("models", default=[])
        for item in raw:
            cfg = ModelConfig(**item)
            self._configs[cfg.id] = cfg
        if not self._configs and settings.default_base_url and settings.default_model:
            await self.add(
                ModelConfig(
                    id="default",
                    name=settings.default_model,
                    base_url=settings.default_base_url,
                    api_key=settings.default_api_key,
                )
            )

    async def _persist(self) -> None:
        await self.store.save("models", [asdict(c) for c in self._configs.values()])

    async def add(self, cfg: ModelConfig) -> ModelConfig:
        self._configs[cfg.id] = cfg
        await self._persist()
        return cfg

    async def remove(self, model_id: str) -> bool:
        if model_id in self._configs:
            del self._configs[model_id]
            await self._persist()
            return True
        return False

    def get(self, model_id: str) -> ModelConfig:
        if model_id not in self._configs:
            raise ModelError(f"未知模型配置: {model_id}")
        return self._configs[model_id]

    def list(self) -> list[ModelConfig]:
        return list(self._configs.values())

    def first_id(self) -> str | None:
        return next(iter(self._configs), None)

    def _headers(self, cfg: ModelConfig) -> dict[str, str]:
        h = {"Content-Type": "application/json", **cfg.extra_headers}
        if cfg.api_key:
            h["Authorization"] = f"Bearer {cfg.api_key}"
        return h

    def _body(self, cfg: ModelConfig, messages: list[dict], tools: list[dict] | None,
              stream: bool, **kw: Any) -> dict:
        body: dict[str, Any] = {
            "model": cfg.name,
            "messages": messages,
            "stream": stream,
            "max_tokens": kw.get("max_tokens") or cfg.max_output_tokens,
        }
        temp = kw.get("temperature", cfg.temperature)
        if temp is not None:
            body["temperature"] = temp
        if tools:
            body["tools"] = tools
            body["tool_choice"] = kw.get("tool_choice", "auto")
        # 思考模式：调用方显式 thinking=False/True 优先（建图/压缩强制关），否则用模型配置
        thinking = kw.get("thinking", cfg.thinking)
        if thinking is not None:
            body["thinking"] = {"type": "enabled" if thinking else "disabled"}
        effort = kw.get("reasoning_effort", cfg.reasoning_effort)
        if effort:
            body["reasoning_effort"] = effort
        # extra_body：先合并配置级，再合并调用级；不覆盖上面的显式字段
        for eb in (cfg.extra_body, kw.get("extra_body")):
            if eb:
                for k, v in eb.items():
                    body.setdefault(k, v)
        return body

    @staticmethod
    def _is_thinking_rejection(status: int, text: str) -> bool:
        """端点因不认识 thinking 参数而 400（如官方 OpenAI 'Unrecognized request
        argument supplied: thinking'）。仅匹配明确指向该参数的拒绝，避免误吞其他错误
        （如 DeepSeek 思考模式下回传缺失 reasoning_content 的 400 不在此列）。"""
        t = text.lower()
        if status != 400 or "thinking" not in t:
            return False
        # 回传契约类 400（如 DeepSeek 'reasoning_content ... must be passed back'）
        # 不是参数拒绝，绝不能降级重试（重试会掩盖真实契约错误）
        if "reasoning_content" in t:
            return False
        return ("unrecognized request argument" in t or "unknown parameter" in t
                or "unsupported parameter" in t or "unexpected keyword" in t
                or "non-canonical field" in t
                or ("extra inputs are not permitted" in t and "'thinking'" in t))

    async def chat(self, model_id: str, messages: list[dict], tools: list[dict] | None = None,
                   **kw: Any) -> dict:
        """非流式：返回完整 assistant message（含 tool_calls）。"""
        cfg = self.get(model_id)
        url = cfg.base_url.rstrip("/") + "/chat/completions"
        body = self._body(cfg, messages, tools, False, **kw)
        resp = await self._client.post(url, headers=self._headers(cfg), json=body)
        if resp.status_code != 200 and "thinking" in body and self._is_thinking_rejection(
                resp.status_code, resp.text):
            # 不支持 thinking 参数的 OpenAI 兼容端点：去掉该字段重试一次。
            # 建图/压缩强制关思考在此类端点上会 400，降级为服务端默认行为，
            # 空输出仍由调用方的 finish_reason=length 诊断兜底。
            body.pop("thinking")
            resp = await self._client.post(url, headers=self._headers(cfg), json=body)
        if resp.status_code != 200:
            raise ModelError(f"模型调用失败 HTTP {resp.status_code}: {resp.text[:500]}", resp.status_code)
        data = resp.json()
        try:
            choice = data["choices"][0]
            msg = choice["message"]
        except (KeyError, IndexError) as e:
            raise ModelError(f"模型响应格式异常: {json.dumps(data)[:500]}") from e
        return {
            "role": "assistant",
            "content": msg.get("content") or "",
            # 思考模式思维链：带 tools 的多轮必须原样回传（DeepSeek 契约），不可丢弃
            "reasoning_content": msg.get("reasoning_content") or "",
            "tool_calls": msg.get("tool_calls"),
            "usage": data.get("usage"),
            "finish_reason": choice.get("finish_reason"),
        }

    async def chat_stream(self, model_id: str, messages: list[dict], tools: list[dict] | None = None,
                          **kw: Any) -> AsyncIterator[dict]:
        """流式：yield {"type":"delta","text":...}，最后 yield {"type":"final","message":{...}}。"""
        cfg = self.get(model_id)
        url = cfg.base_url.rstrip("/") + "/chat/completions"
        body = self._body(cfg, messages, tools, True, **kw)
        text_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_acc: dict[int, dict] = {}
        usage = None
        finish_reason = None
        stream_ctx = self._client.stream("POST", url, headers=self._headers(cfg), json=body)
        resp = await stream_ctx.__aenter__()
        entered = True
        try:
            if resp.status_code != 200:
                detail = (await resp.aread()).decode("utf-8", "replace")[:500]
                if "thinking" in body and self._is_thinking_rejection(resp.status_code, detail):
                    # 与 chat 同款降级：端点不认识 thinking 参数时去掉后重试一次
                    await stream_ctx.__aexit__(None, None, None)
                    entered = False
                    body.pop("thinking")
                    stream_ctx = self._client.stream("POST", url, headers=self._headers(cfg), json=body)
                    resp = await stream_ctx.__aenter__()
                    entered = True
                    if resp.status_code != 200:
                        detail = (await resp.aread()).decode("utf-8", "replace")[:500]
                        raise ModelError(f"模型调用失败 HTTP {resp.status_code}: {detail}", resp.status_code)
                else:
                    raise ModelError(f"模型调用失败 HTTP {resp.status_code}: {detail}", resp.status_code)
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    break
                try:
                    chunk = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                if chunk.get("usage"):
                    usage = chunk["usage"]
                for choice in chunk.get("choices") or []:
                    if choice.get("finish_reason"):
                        finish_reason = choice["finish_reason"]
                    delta = choice.get("delta") or {}
                    if delta.get("reasoning_content"):
                        reasoning_parts.append(delta["reasoning_content"])
                        yield {"type": "reasoning_delta", "text": delta["reasoning_content"]}
                    if delta.get("content"):
                        text_parts.append(delta["content"])
                        yield {"type": "delta", "text": delta["content"]}
                    for tc in delta.get("tool_calls") or []:
                        idx = tc.get("index", 0)
                        acc = tool_acc.setdefault(idx, {
                            "id": "", "type": "function",
                            "function": {"name": "", "arguments": ""},
                        })
                        if tc.get("id"):
                            acc["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            # 规范流 name 只在首帧出现；兼容实现可能分片或重发全量：
                            # 新片段以已累积名开头 → 视为更完整的名字，替换；否则按续片追加
                            cur = acc["function"]["name"]
                            new = fn["name"]
                            if not cur or new.startswith(cur):
                                acc["function"]["name"] = new
                            else:
                                acc["function"]["name"] = cur + new
                        if fn.get("arguments"):
                            acc["function"]["arguments"] += fn["arguments"]
            tool_calls = None
            if tool_acc:
                tool_calls = []
                for i in sorted(tool_acc):
                    tc = tool_acc[i]
                    if not tc["function"]["name"]:
                        continue  # 无名调用无法执行，丢弃（避免向模型回填非法 tool 消息）
                    if not tc["id"]:
                        tc["id"] = f"call_{uuid.uuid4().hex[:12]}"
                    tool_calls.append(tc)
                tool_calls = tool_calls or None
            yield {
                "type": "final",
                "message": {
                    "role": "assistant",
                    "content": "".join(text_parts),
                    "reasoning_content": "".join(reasoning_parts),
                    "tool_calls": tool_calls,
                    "usage": usage,
                    "finish_reason": finish_reason,
                },
            }
        finally:
            if entered:
                await stream_ctx.__aexit__(None, None, None)

    async def aclose(self) -> None:
        await self._client.aclose()