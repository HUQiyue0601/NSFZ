"""知识连通图检索服务：为 harness 提供图存储、分层筛选、标注与算法教学链。"""
from __future__ import annotations

__version__ = "0.1.0"


def main() -> None:
    import uvicorn

    from .config import settings

    uvicorn.run("kgraph.app:app", host=settings.host, port=settings.port, reload=False)