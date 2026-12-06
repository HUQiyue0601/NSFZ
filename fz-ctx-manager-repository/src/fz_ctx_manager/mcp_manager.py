"""MCP 接入：Streamable HTTP + stdio。每个 server 一个常驻连接任务，工具注册为 mcp_<server>_<tool>。"""
from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, asdict

from mcp import Client, StdioServerParameters

from .storage import JsonStore
from .tools import Tool, ToolContext, ToolRegistry


@dataclass
class MCPServerConfig:
    name: str
    transport: str  # "http" | "stdio"
    url: str = ""  # http
    command: str = ""  # stdio
    args: list[str] | None = None
    env: dict[str, str] | None = None
    headers: dict[str, str] | None = None
    cwd: str | None = None  # stdio 子进程工作目录（如 kviz 的 .kviz 根）
    tool_timeout: float = 300.0  # 单次工具调用超时（秒）；渲染类工具可能分钟级


def _result_to_text(result, asset_dir=None) -> str:
    parts: list[str] = []
    for block in getattr(result, "content", []) or []:
        t = getattr(block, "type", None)
        if t == "text":
            parts.append(block.text)
        elif t == "image":
            # 图片落盘为资产并给 URL：多模态模型可据此看图自检（如 kviz_preview 帧）。
            # 不落盘时退化为文字占位。
            data = getattr(block, "data", "") or ""
            mime = getattr(block, "mime_type", "") or "image/png"
            saved = _save_image_asset(data, mime, asset_dir) if asset_dir else None
            if saved:
                parts.append(f"[image {mime} 已保存: {saved['url']} （本地路径 {saved['path']}）]")
            else:
                parts.append(f"[image {mime} base64 略]")
        elif t == "audio":
            parts.append(f"[audio {getattr(block, 'mime_type', '')} base64 略]")
        elif t == "resource":
            res = getattr(block, "resource", None)
            parts.append(getattr(res, "text", "") or f"[resource {getattr(res, 'uri', '')}]")
        elif t == "resource_link":
            parts.append(f"[resource_link {getattr(block, 'uri', '')}]")
        else:
            parts.append(str(block))
    structured = getattr(result, "structured_content", None)
    if structured and not parts:
        parts.append(json.dumps(structured, ensure_ascii=False))
    text = "\n".join(parts) or "[空结果]"
    if getattr(result, "is_error", False):
        return json.dumps({"error": text}, ensure_ascii=False)
    return text


def _save_image_asset(b64: str, mime: str, asset_dir) -> dict | None:
    import base64
    import uuid
    from pathlib import Path

    try:
        blob = base64.b64decode(b64)
    except Exception:
        return None
    if not blob:
        return None
    ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp",
           "image/gif": ".gif"}.get(mime.split(";")[0].strip(), ".png")
    asset_dir = Path(asset_dir)
    asset_dir.mkdir(parents=True, exist_ok=True)
    name = f"mcp-{uuid.uuid4().hex[:12]}{ext}"
    (asset_dir / name).write_bytes(blob)
    return {"path": str(asset_dir / name), "url": f"/api/assets/{name}"}


def _flatten_exception(e: BaseException) -> str:
    """anyio TaskGroup 会把真实异常包成 ExceptionGroup；展开取首个叶子异常。"""
    while isinstance(e, BaseExceptionGroup) and e.exceptions:
        e = e.exceptions[0]
    return f"{type(e).__name__}: {e}" if str(e) else type(e).__name__


class _Connection:
    def __init__(self, cfg: MCPServerConfig, registry: ToolRegistry, asset_dir=None):
        self.cfg = cfg
        self.registry = registry
        self.asset_dir = asset_dir
        self.status = "connecting"
        self.error = ""
        self.tool_names: list[str] = []
        self._client: Client | None = None
        self._ready = asyncio.Event()
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        cfg = self.cfg
        try:
            if cfg.transport == "http":
                import httpx2
                from mcp.client.streamable_http import streamable_http_client
                # SDK 推荐超时：30s 常规 / 300s SSE 读（长连接 GET 流不能被 60s 读超时掐断）
                http_client = httpx2.AsyncClient(headers=cfg.headers or {},
                                                 timeout=httpx2.Timeout(30.0, read=300.0))
                async with http_client:
                    transport = streamable_http_client(cfg.url, http_client=http_client)
                    await self._serve(Client(transport))
                return
            else:
                params = StdioServerParameters(command=cfg.command, args=cfg.args or [],
                                               env=cfg.env or None, cwd=cfg.cwd)
                await self._serve(Client(params))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            self.status = "error"
            self.error = _flatten_exception(e)
            self._ready.set()
        finally:
            self.registry.unregister_source(f"mcp:{cfg.name}")
            self._client = None

    async def _serve(self, client: Client) -> None:
        cfg = self.cfg
        async with client:
            self._client = client
            listed = await client.list_tools()
            for t in listed.tools:
                fname = f"mcp_{cfg.name}_{t.name}"
                # mcp 2.x 的 Tool 字段是 snake_case（input_schema），无 inputSchema 属性
                schema = t.input_schema if isinstance(t.input_schema, dict) else {"type": "object"}
                self.registry.register(Tool(
                    name=fname,
                    description=(t.description or "")[:1000],
                    parameters=schema,
                    handler=self._make_handler(t.name),
                    source=f"mcp:{cfg.name}",
                ))
                self.tool_names.append(fname)
            self.status = "connected"
            self._ready.set()
            await self._stop.wait()

    def _make_handler(self, remote_name: str):
        async def handler(args: dict, ctx: ToolContext):
            if self._client is None or self.status != "connected":
                raise RuntimeError(f"MCP server {self.cfg.name} 未连接: {self.error}")
            try:
                # 工具调用硬超时：渲染类工具可能分钟级，但绝不能无限挂死会话锁
                result = await asyncio.wait_for(
                    self._client.call_tool(remote_name, args),
                    timeout=max(1.0, self.cfg.tool_timeout),
                )
            except asyncio.TimeoutError:
                raise RuntimeError(
                    f"MCP 工具 {remote_name} 调用超时（{self.cfg.tool_timeout}s，可配 tool_timeout）")
            except Exception as e:
                raise RuntimeError(_flatten_exception(e)) from e
            return _result_to_text(result, self.asset_dir)
        return handler

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            try:
                await asyncio.wait_for(asyncio.shield(self._task), timeout=10)
            except asyncio.TimeoutError:
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass  # 我们主动取消，属预期
                except Exception:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception:
                pass  # 连接任务自身已把错误记入 status/error
        self.registry.unregister_source(f"mcp:{self.cfg.name}")


class MCPManager:
    def __init__(self, store: JsonStore, registry: ToolRegistry):
        self.store = store
        self.registry = registry
        self.connections: dict[str, _Connection] = {}
        self._configs: dict[str, MCPServerConfig] = {}

    async def init(self) -> None:
        raw = await self.store.load("mcp_servers", default=[])
        for item in raw:
            cfg = MCPServerConfig(**item)
            self._configs[cfg.name] = cfg
            conn = _Connection(cfg, self.registry, self.store.root / "assets")
            self.connections[cfg.name] = conn
            conn.start()

    async def add(self, cfg: MCPServerConfig, wait_ready: float = 15.0) -> dict:
        if cfg.name in self.connections:
            # 重连替换：只断旧连接，不动持久化（下面立即写入新配置）
            old = self.connections.pop(cfg.name, None)
            if old is not None:
                await old.stop()
        self._configs[cfg.name] = cfg
        await self.store.save("mcp_servers", [asdict(c) for c in self._configs.values()])
        conn = _Connection(cfg, self.registry, self.store.root / "assets")
        self.connections[cfg.name] = conn
        conn.start()
        try:
            await asyncio.wait_for(conn._ready.wait(), timeout=wait_ready)
        except asyncio.TimeoutError:
            pass
        return self.status(cfg.name)

    async def remove(self, name: str) -> bool:
        conn = self.connections.pop(name, None)
        if conn is None:
            return False
        await conn.stop()
        self._configs.pop(name, None)
        await self.store.save("mcp_servers", [asdict(c) for c in self._configs.values()])
        return True

    def status(self, name: str | None = None) -> dict:
        if name:
            conn = self.connections.get(name)
            if conn is None:
                return {"error": f"未知 MCP server: {name}"}
            cfg = asdict(conn.cfg)
            # env 可能含密钥（注册方注入的完整环境），对外脱敏只留键名
            if cfg.get("env"):
                cfg["env"] = {k: "***" for k in cfg["env"]}
            if cfg.get("headers"):
                cfg["headers"] = {k: "***" for k in cfg["headers"]}
            return {"name": name, "status": conn.status, "error": conn.error,
                    "tools": conn.tool_names, "config": cfg}
        return {"servers": [self.status(n) for n in self.connections]}

    async def aclose(self) -> None:
        # 进程收尾：断开连接但保留持久化配置（重启自动重连）
        for name in list(self.connections):
            conn = self.connections.pop(name, None)
            if conn is not None:
                await conn.stop()