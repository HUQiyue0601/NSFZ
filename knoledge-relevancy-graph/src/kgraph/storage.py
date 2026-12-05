"""JSON 落盘：单写锁 + 原子替换（tmp + os.replace）。原生实现。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any


class JsonStore:
    """一个命名空间一个 JSON 文件；内存缓存，显式 save 落盘。"""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._cache: dict[str, Any] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, name: str) -> asyncio.Lock:
        if name not in self._locks:
            self._locks[name] = asyncio.Lock()
        return self._locks[name]

    def _path(self, name: str) -> Path:
        """名字 → 文件名，**保证单射**：不同 name 绝不落到同一文件。

        纯替换非法字符会碰撞（"s:1"/"s.1"/"s 1" 都变 "s_1"），
        导致两个会话共用一份落盘、重启后互相覆盖、删一个误删另一个。
        这里对每个被替换的字符追加其码点转义，使原名可无损还原。

        转义标记 `_` 自身也必须转义，否则 "s:1" → "s_3a_1" 与字面量
        "s_3a_1" 撞名（实测碰撞）。故 `_` 走转义分支。

        大写字母同样转义：Windows/macOS 文件系统大小写不敏感，
        "S1" 与 "s1" 会共用文件（实测跨会话覆盖 + 误删）。
        现有全小写 id（harness 生成 `s-`+hex）的文件名不变，无迁移问题。
        """
        parts: list[str] = []
        for c in name:
            # 大写字母也必须转义：Windows/macOS 文件系统大小写不敏感，
            # "graph-A" 与 "graph-a" 会落到同一文件，造成跨会话覆盖/误删。
            # 只原样保留数字、小写字母与 '-'（无大小写折叠风险）。
            if c != "_" and (c.isdigit() or c == "-" or (c.isalpha() and c.lower() == c)):
                parts.append(c)
            else:
                parts.append(f"_{ord(c):x}_")
        safe = "".join(parts)
        # 超长名字（Windows 路径上限）截断后附原名哈希。
        # 截断结果长度必须 **>120**，否则"截断域"与"未截断域(≤120)"相交：
        # 可构造一个短名字，其 safe 恰好等于某长名字的截断结果 → 碰撞覆盖。
        # 100 + 1 + 32 = 133 > 120，两域不相交，单射成立。
        if len(safe) > 120:
            digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:32]
            safe = f"{safe[:100]}-{digest}"
        return self.root / f"{safe}.json"

    async def load(self, name: str, default: Any = None) -> Any:
        async with self._lock(name):
            if name in self._cache:
                return self._cache[name]
            p = self._path(name)
            data = default
            if p.exists():
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError, OSError):
                    # 落盘损坏（掉电/半截写入）不应让整个会话不可用：
                    # 退化为 default，下次 save 自然覆盖修复。
                    data = default
            self._cache[name] = data
            return data

    async def save(self, name: str, data: Any) -> None:
        async with self._lock(name):
            p = self._path(name)
            fd, tmp = tempfile.mkstemp(dir=str(self.root), suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    # allow_nan=False：NaN/inf 不是合法 JSON，宁可报错也不写坏文件
                    json.dump(data, f, ensure_ascii=False, indent=1, allow_nan=False)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, p)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            # 落盘成功后才更新缓存，避免写失败时内存与磁盘不一致
            self._cache[name] = data

    async def delete(self, name: str) -> None:
        async with self._lock(name):
            self._cache.pop(name, None)
            p = self._path(name)
            if p.exists():
                p.unlink()