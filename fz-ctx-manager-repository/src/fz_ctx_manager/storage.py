"""纯内存 + JSON 落盘存储。单写锁 + 原子替换（tmp + os.replace）。"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
from pathlib import Path
from typing import Any


class JsonStore:
    """一个命名空间一个 JSON 文件；内存缓存，显式 save 落盘。"""

    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self._cache: dict[str, Any] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, name: str) -> asyncio.Lock:
        if name not in self._locks:
            self._locks[name] = asyncio.Lock()
        return self._locks[name]

    def _path(self, name: str) -> Path:
        # 保留分隔符语义：非法字符替换为 '_'，避免 "a/b" 与 "ab" 归一化后碰撞
        safe = "".join(c if (c.isalnum() or c in "-_") else "_" for c in name)
        return self.root / f"{safe}.json"

    async def load(self, name: str, default: Any = None) -> Any:
        async with self._lock(name):
            if name in self._cache:
                return self._cache[name]
            p = self._path(name)
            if p.exists():
                data = json.loads(p.read_text(encoding="utf-8"))
            else:
                data = default
            self._cache[name] = data
            return data

    async def save(self, name: str, data: Any) -> None:
        async with self._lock(name):
            self._cache[name] = data
            p = self._path(name)
            fd, tmp = tempfile.mkstemp(dir=str(self.root), suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=1)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, p)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)

    async def delete(self, name: str) -> None:
        async with self._lock(name):
            self._cache.pop(name, None)
            p = self._path(name)
            if p.exists():
                p.unlink()

    def list_names(self) -> list[str]:
        return [p.stem for p in self.root.glob("*.json")]