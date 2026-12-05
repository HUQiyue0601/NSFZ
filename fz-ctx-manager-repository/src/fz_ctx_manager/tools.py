"""工具注册表：内置工具 + MCP 工具 + 前端 WS 工具，统一 OpenAI function schema。"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

ToolHandler = Callable[[dict, "ToolContext"], Awaitable[Any]]


@dataclass
class ToolContext:
    session_id: str
    subagent_id: str | None = None  # 子代理调用时非空


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict  # JSON Schema
    handler: ToolHandler
    source: str = "builtin"  # builtin | mcp:<server> | frontend
    allowed_for_subagents: bool = True

    def schema(self) -> dict:
        return {"type": "function", "function": {
            "name": self.name, "description": self.description, "parameters": self.parameters,
        }}


class ToolRegistry:
    def __init__(self):
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def unregister(self, name: str) -> None:
        self._tools.pop(name, None)

    def unregister_source(self, source: str) -> None:
        for name in [n for n, t in self._tools.items() if t.source == source]:
            del self._tools[name]

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def schemas(self, include_frontend: bool = True, for_subagent: bool = False) -> list[dict]:
        out = []
        for t in self._tools.values():
            if not include_frontend and t.source == "frontend":
                continue
            if for_subagent and not t.allowed_for_subagents:
                continue
            out.append(t.schema())
        return out

    async def call(self, name: str, arguments: dict | str, ctx: ToolContext) -> str:
        tool = self._tools.get(name)
        if tool is None:
            return json.dumps({"error": f"未知工具: {name}"}, ensure_ascii=False)
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments or "{}")
            except json.JSONDecodeError:
                return json.dumps({"error": "工具参数不是合法 JSON"}, ensure_ascii=False)
        try:
            result = await tool.handler(arguments, ctx)
        except Exception as e:
            return json.dumps({"error": f"{type(e).__name__}: {e}"}, ensure_ascii=False)
        if isinstance(result, str):
            return result
        return json.dumps(result, ensure_ascii=False, default=str)