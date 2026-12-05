"""配置：.env + 环境变量。算法参数集中在此，便于调参与复现。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _f(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _i(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _b(name: str, default: bool) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class AlgoParams:
    """检索算法参数。含义见 docs/设计方案.md §5。"""

    eps: float = field(default_factory=lambda: _f("KG_EPS", 0.05))
    terrain: float = field(default_factory=lambda: _f("KG_TERRAIN", 0.35))
    reverse_penalty: float = field(default_factory=lambda: _f("KG_REVERSE_PENALTY", 1.6))
    hub_lambda: float = field(default_factory=lambda: _f("KG_HUB_LAMBDA", 1.5))
    tau: float = field(default_factory=lambda: _f("KG_TAU", 1.5))
    route_abs: float = field(default_factory=lambda: _f("KG_ROUTE_ABS", 1.2))
    route_ratio: float = field(default_factory=lambda: _f("KG_ROUTE_RATIO", 2.5))
    route_jaccard: float = field(default_factory=lambda: _f("KG_ROUTE_JACCARD", 0.8))
    k_routes: int = field(default_factory=lambda: _i("KG_K_ROUTES", 3))
    max_chain: int = field(default_factory=lambda: _i("KG_MAX_CHAIN", 10))
    max_closure: int = field(default_factory=lambda: _i("KG_MAX_CLOSURE", 5))
    score_floor: float = field(default_factory=lambda: _f("KG_SCORE_FLOOR", 0.15))
    readiness_exp: float = field(default_factory=lambda: _f("KG_READINESS_EXP", 1.5))
    # 关系传导系数：contrast_value 最小——它是讲解手法提示而非知识邻近性
    kappa: dict[str, float] = field(default_factory=lambda: {
        "prerequisite": 1.0, "contains": 0.9, "applies": 0.8,
        "similar": 0.6, "relates": 0.35, "contrast_value": 0.25,
    })

    def __post_init__(self) -> None:
        """把参数钳到合法域。环境变量可能给出 0/负数/NaN，
        直接用会让 max_chain=0 时 answer 丢失本体、tau=0 时除零、κ=0 时除零。
        """
        import math

        def pos(v: float, default: float, lo: float = 1e-6, hi: float = 1e6) -> float:
            try:
                f = float(v)
            except (TypeError, ValueError):
                return default
            if not math.isfinite(f):
                return default
            return min(hi, max(lo, f))

        self.eps = pos(self.eps, 0.05)
        self.terrain = pos(self.terrain, 0.35, 0.0, 0.95)
        self.reverse_penalty = pos(self.reverse_penalty, 1.6, 1.0)
        self.hub_lambda = pos(self.hub_lambda, 1.5, 0.0)
        self.tau = pos(self.tau, 1.5)
        self.route_abs = pos(self.route_abs, 1.2, 0.0)
        self.route_ratio = pos(self.route_ratio, 2.5, 1.0)
        self.route_jaccard = pos(self.route_jaccard, 0.8, 0.0, 1.0)
        self.score_floor = pos(self.score_floor, 0.15, 0.0, 1.0)
        self.readiness_exp = pos(self.readiness_exp, 1.5, 0.1)
        self.k_routes = max(1, int(self.k_routes or 1))
        self.max_chain = max(1, int(self.max_chain or 1))
        self.max_closure = max(0, int(self.max_closure or 0))
        self.kappa = {k: pos(v, 0.35) for k, v in (self.kappa or {}).items()}
        for rel, default in (("prerequisite", 1.0), ("contains", 0.9), ("applies", 0.8),
                             ("similar", 0.6), ("relates", 0.35), ("contrast_value", 0.25)):
            self.kappa.setdefault(rel, default)

    def as_dict(self) -> dict:
        return {
            "eps": self.eps, "terrain": self.terrain,
            "reverse_penalty": self.reverse_penalty, "hub_lambda": self.hub_lambda,
            "tau": self.tau, "route_abs": self.route_abs, "route_ratio": self.route_ratio,
            "route_jaccard": self.route_jaccard, "k_routes": self.k_routes,
            "max_chain": self.max_chain, "max_closure": self.max_closure,
            "score_floor": self.score_floor, "readiness_exp": self.readiness_exp,
            "kappa": dict(self.kappa),
        }


@dataclass
class Settings:
    host: str = field(default_factory=lambda: os.environ.get("KG_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: _i("KG_PORT", 8400))
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("KG_DATA_DIR", "./data")))
    harness_url: str = field(default_factory=lambda: os.environ.get("KG_HARNESS_URL", "http://127.0.0.1:8300").rstrip("/"))
    harness_timeout: float = field(default_factory=lambda: _f("KG_HARNESS_TIMEOUT", 20.0))
    auto_register: bool = field(default_factory=lambda: _b("KG_AUTO_REGISTER", True))
    tool_prefix: str = field(default_factory=lambda: os.environ.get("KG_TOOL_PREFIX", "kg"))
    build_timeout: float = field(default_factory=lambda: _f("KG_BUILD_TIMEOUT", 600.0))
    #: 工具调用内等待建图的上限。必须**小于** harness 的 FZ_FRONTEND_TOOL_TIMEOUT
    #: （默认 60s），否则首次建图必然超时、结果被 harness 丢弃。
    #: 超过此上限就返回 building + task_id，让 agent 稍后再调 import（幂等）。
    tool_wait_budget: float = field(default_factory=lambda: _f("KG_TOOL_WAIT_BUDGET", 45.0))
    algo: AlgoParams = field(default_factory=AlgoParams)


settings = Settings()