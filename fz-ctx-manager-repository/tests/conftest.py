"""测试夹具：随机样本生成 + mock 模型服务 + 临时数据目录。

遵循开发要求：不用专用固定样本，用随机生成的书/消息验证普适性。
"""
from __future__ import annotations

import random
import string
import threading
import time
from pathlib import Path

import pytest
import uvicorn

from fz_ctx_manager.config import settings
from fz_ctx_manager.mock_model import create_mock_app


@pytest.fixture(autouse=True)
def _isolate_settings(monkeypatch):
    """与本机 .env/环境变量隔离，固定为文档默认值。

    否则 models.init() 会自动创建 id=default 的真实/示例端点配置，
    且 first_id() 优先命中它，测试流量会离开 mock（README 建议复制
    .env.example，其中示例值非空，必须保证测试不受影响）。
    """
    monkeypatch.setattr(settings, "default_base_url", "")
    monkeypatch.setattr(settings, "default_api_key", "")
    monkeypatch.setattr(settings, "default_model", "")
    monkeypatch.setattr(settings, "compress_threshold", 0.75)
    monkeypatch.setattr(settings, "keep_recent_turns", 6)
    monkeypatch.setattr(settings, "max_agent_steps", 16)
    monkeypatch.setattr(settings, "frontend_tool_timeout", 60.0)
    monkeypatch.setattr(settings, "graph_retrieval_url", "")
    monkeypatch.setattr(settings, "graph_retrieval_timeout", 10.0)


def rand_word(rng: random.Random, n: int = 8) -> str:
    return "".join(rng.choices(string.ascii_lowercase, k=n))


def rand_sentence(rng: random.Random, words: int = 12) -> str:
    return " ".join(rand_word(rng, rng.randint(3, 10)) for _ in range(words)) + "."


def rand_book_md(rng: random.Random, chapters: int = 4, paras_per_ch: int = 5) -> tuple[str, list[str]]:
    """随机 Markdown 书；返回 (文本, 章节标题列表)。"""
    titles = [f"{rand_word(rng).capitalize()} {rand_word(rng).capitalize()}" for _ in range(chapters)]
    parts = []
    for t in titles:
        body = "\n\n".join(rand_sentence(rng, rng.randint(15, 40)) for _ in range(paras_per_ch))
        parts.append(f"# {t}\n\n{body}")
    return "\n\n".join(parts), titles


@pytest.fixture()
def rng():
    seed = random.SystemRandom().randrange(2**32)
    print(f"random seed: {seed}")
    return random.Random(seed)


class MockServer:
    def __init__(self, script=None, *, reasoning=False, strict_reasoning=False):
        self.app = create_mock_app(script, reasoning=reasoning, strict_reasoning=strict_reasoning)
        self.config = uvicorn.Config(self.app, host="127.0.0.1", port=0, log_level="warning")
        self.server = uvicorn.Server(self.config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self):
        self.thread.start()
        for _ in range(200):
            if self.server.started and self.server.servers:
                sock = self.server.servers[0].sockets[0]
                self.port = sock.getsockname()[1]
                return self
            time.sleep(0.05)
        raise RuntimeError("mock server 启动失败")

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def stop(self):
        self.server.should_exit = True
        self.thread.join(timeout=10)


@pytest.fixture()
def mock_server():
    srv = MockServer().start()
    yield srv
    srv.stop()


@pytest.fixture()
def data_dir(tmp_path: Path) -> Path:
    return tmp_path / "data"