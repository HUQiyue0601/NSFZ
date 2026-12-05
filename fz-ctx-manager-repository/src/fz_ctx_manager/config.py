"""全局配置：环境变量 + .env。凭据只从环境读取，不落库不入 git。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _f(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def _i(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


@dataclass
class Settings:
    host: str = field(default_factory=lambda: os.environ.get("FZ_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: _i("FZ_PORT", 8300))
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("FZ_DATA_DIR", "./data")))
    compress_threshold: float = field(default_factory=lambda: _f("FZ_COMPRESS_THRESHOLD", 0.75))
    keep_recent_turns: int = field(default_factory=lambda: _i("FZ_KEEP_RECENT_TURNS", 6))
    graph_retrieval_url: str = field(default_factory=lambda: os.environ.get("GRAPH_RETRIEVAL_URL", "").rstrip("/"))
    graph_retrieval_timeout: float = field(default_factory=lambda: _f("GRAPH_RETRIEVAL_TIMEOUT", 10.0))
    default_base_url: str = field(default_factory=lambda: os.environ.get("FZ_DEFAULT_BASE_URL", ""))
    default_api_key: str = field(default_factory=lambda: os.environ.get("FZ_DEFAULT_API_KEY", ""))
    default_model: str = field(default_factory=lambda: os.environ.get("FZ_DEFAULT_MODEL", ""))
    # agent 循环单轮最大工具步数
    max_agent_steps: int = field(default_factory=lambda: _i("FZ_MAX_AGENT_STEPS", 16))
    # 前端工具反向调用超时（秒）
    frontend_tool_timeout: float = field(default_factory=lambda: _f("FZ_FRONTEND_TOOL_TIMEOUT", 60.0))


settings = Settings()