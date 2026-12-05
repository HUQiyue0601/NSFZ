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
    context_window: int = 128_000
    max_output_tokens: int = 4096
    supports_vision: bool = True
    temperature: float | None = None
    extra_headers: dict[str, str] = field(default_factory=dict)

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
        if kw.get("extra_body"):
            body.update(kw["extra_body"])
        return body

    async def chat(self, model_id: str, messages: list[dict], tools: list[dict] | None = None,
                   **kw: Any) -> dict:
        """非流式：返回完整 assistant message（含 tool_calls）。"""
        cfg = self.get(model_id)
        url = cfg.base_url.rstrip("/") + "/chat/completions"
        resp = await self._client.post(url, headers=self._headers(cfg),
                                       json=self._body(cfg, messages, tools, False, **kw))
        if resp.status_code != 200:
            raise ModelError(f"模型调用失败 HTTP {resp.status_code}: {resp.text[:500]}", resp.status_code)
        data = resp.json()
        try:
            msg = data["choices"][0]["message"]
        except (KeyError, IndexError) as e:
            raise ModelError(f"模型响应格式异常: {json.dumps(data)[:500]}") from e
        return {
            "role": "assistant",
            "content": msg.get("content") or "",
            "tool_calls": msg.get("tool_calls"),
            "usage": data.get("usage"),
        }

    async def chat_stream(self, model_id: str, messages: list[dict], tools: list[dict] | None = None,
                          **kw: Any) -> AsyncIterator[dict]:
        """流式：yield {"type":"delta","text":...}，最后 yield {"type":"final","message":{...}}。"""
        cfg = self.get(model_id)
        url = cfg.base_url.rstrip("/") + "/chat/completions"
        body = self._body(cfg, messages, tools, True, **kw)
        text_parts: list[str] = []
        tool_acc: dict[int, dict] = {}
        usage = None
        finish_reason = None
        async with self._client.stream("POST", url, headers=self._headers(cfg), json=body) as resp:
            if resp.status_code != 200:
                detail = (await resp.aread()).decode("utf-8", "replace")[:500]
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
                "tool_calls": tool_calls,
                "usage": usage,
                "finish_reason": finish_reason,
            },
        }

    async def aclose(self) -> None:
        await self._client.aclose()