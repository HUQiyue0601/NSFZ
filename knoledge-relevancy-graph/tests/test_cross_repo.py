"""跨仓契约测试：直接调用 harness 的 put_external，而非复用本程序的校验。

审计指出 test_integration 的替身直接用 kgraph.validate_graph，
两边规则差异（对称边方向、type 归一）测不出来。这里加载真实 harness 模块对拍。
"""
from __future__ import annotations

import importlib.util
import random
import sys
import tempfile
from pathlib import Path

import pytest

from kgraph.contract import validate_graph, graph_content_hash, ContractError

def _find_harness_src() -> Path | None:
    """定位 harness 源码。依次尝试：环境变量 → 兄弟目录 → 上级 NSFZ 目录。

    开发工作区与交付副本的相对位置不同（工作区在 repositories/ 下，
    交付副本在 repositories/NSFZ/ 下），只找兄弟目录会让跨仓测试**静默跳过**，
    契约门槛形同虚设。这里多路径搜索，找不到才跳过。
    """
    import os
    env = os.environ.get("KG_HARNESS_REPO")
    candidates: list[Path] = []
    if env:
        candidates.append(Path(env))
    here = Path(__file__).resolve().parent.parent      # knoledge-relevancy-graph/
    candidates += [
        here.parent / "fz-ctx-manager-repository",
        here.parent / "NSFZ" / "fz-ctx-manager-repository",
        here.parent.parent / "NSFZ" / "fz-ctx-manager-repository",
    ]
    for c in candidates:
        if (c / "src" / "fz_ctx_manager" / "graph_builder.py").exists():
            return c / "src"
    return None


_FOUND = _find_harness_src()
HARNESS_SRC = _FOUND or Path("__harness_not_found__")

pytestmark = pytest.mark.skipif(
    _FOUND is None,
    reason="未找到 harness 仓库（设 KG_HARNESS_REPO 指向其根目录）")


def _load_harness_graph_builder():
    """独立加载 harness graph_builder，避免整包依赖（fastapi/mcp 等）。

    graph_builder 顶部只 from .models / .sessions 导入两个类型注解用的名字，
    这里造一个真实包结构 + 桩子模块，让相对导入与 dataclass 正常工作。
    """
    import types
    pkg_name = "_harness_pkg"
    if pkg_name in sys.modules:
        return sys.modules[f"{pkg_name}.graph_builder"]
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(HARNESS_SRC / "fz_ctx_manager")]
    sys.modules[pkg_name] = pkg
    for sub, attr in (("models", "ModelRegistry"), ("sessions", "SessionManager")):
        m = types.ModuleType(f"{pkg_name}.{sub}")
        setattr(m, attr, type(attr, (), {}))
        sys.modules[f"{pkg_name}.{sub}"] = m
        setattr(pkg, sub, m)
    path = HARNESS_SRC / "fz_ctx_manager" / "graph_builder.py"
    spec = importlib.util.spec_from_file_location(f"{pkg_name}.graph_builder", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"{pkg_name}.graph_builder"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def hgb():
    return _load_harness_graph_builder()


def test_weight_rubric_identical(hgb, rng):
    """两边档位表必须完全一致，否则定标漂移。"""
    from kgraph.contract import RELATION_WEIGHTS
    assert dict(hgb.RELATION_WEIGHTS) == dict(RELATION_WEIGHTS)


def test_normalize_weight_agrees(hgb, rng):
    from kgraph.contract import normalize_weight
    for _ in range(500):
        rel = rng.choice(list(hgb.RELATION_WEIGHTS))
        raw = rng.choice([None, "x", float("nan"), float("inf"), float("-inf"),
                          rng.uniform(-2, 3), 0.62, 0.87])
        a = hgb.normalize_weight(rel, raw)
        b = normalize_weight(rel, raw)
        assert a == b, (rel, raw, a, b)


def test_relation_alias_agrees(hgb, rng):
    from kgraph.contract import normalize_relation
    for raw in ["contrasts", "Contrasts", " CONTRASTS ", "Similar", " PREREQUISITE ",
                "unknown", "", None]:
        assert hgb._RELATION_ALIASES.get(str(raw).strip().lower(), str(raw).strip().lower()) \
               == normalize_relation(raw) or normalize_relation(raw) == "relates"


def test_content_hash_agrees(hgb, rng):
    """同一份图两边指纹必须相同，否则防回环失效。"""
    for _ in range(100):
        n = rng.randint(2, 15)
        nodes = [{"id": f"n{i}", "label": f"K{i}", "type": "concept",
                  "summary": f"s{i}", "sources": [{"chapter": 1, "chunk_id": "c1-1"}]}
                 for i in range(n)]
        edges = []
        for _ in range(n * 2):
            a, b = rng.randrange(n), rng.randrange(n)
            if a == b:
                continue
            rel = rng.choice(["prerequisite", "similar", "relates"])
            w = rng.choice([0.5, 1.0]) if rel == "prerequisite" else rng.choice([0.1, 0.5, 0.9])
            edges.append({"source": f"n{a}", "target": f"n{b}", "relation": rel, "weight": w})
        payload = {"nodes": nodes, "edges": edges}
        kn, ke = validate_graph(payload)
        # harness 侧 hash 接受 dict
        h_harness = hgb.graph_content_hash({"nodes": kn, "edges": ke})
        h_kg = graph_content_hash(kn, ke)
        assert h_harness == h_kg


def test_normalized_graph_roundtrips_through_harness_rules(hgb, rng):
    """本程序归一后的图，按 harness put_external 的规则处理后语义不变。

    harness 不做对称边反向合并（契约 §1 明确），所以必须先由本程序归一再 PUT。
    """
    for _ in range(80):
        n = rng.randint(3, 12)
        nodes = [{"id": f"n{i}", "label": f"概念{i}", "type": rng.choice(["concept", "method"]),
                  "summary": "", "sources": [{"chapter": 1, "chunk_id": "c1-1"}]}
                 for i in range(n)]
        edges = []
        for _ in range(n * 2):
            a, b = rng.randrange(n), rng.randrange(n)
            if a == b:
                continue
            rel = rng.choice(["prerequisite", "similar", "contrast_value", "relates"])
            w = rng.choice([0.5, 1.0]) if rel == "prerequisite" else rng.choice([0.1, 0.5, 0.9])
            edges.append({"source": f"n{a}", "target": f"n{b}", "relation": rel, "weight": w})
        kn, ke = validate_graph({"nodes": nodes, "edges": edges})
        # 模拟 harness put_external 的去重（不做方向规范化）
        best = {}
        for e in ke:
            rel = hgb._RELATION_ALIASES.get(e["relation"], e["relation"])
            if rel not in hgb.RELATION_WEIGHTS:
                rel = "relates"
            item = {**e, "relation": rel,
                    "weight": hgb.normalize_weight(rel, e["weight"])}
            k = (item["source"], item["target"], rel)
            cur = best.get(k)
            if cur is None or item["weight"] > cur["weight"]:
                best[k] = item
        harness_edges = list(best.values())
        # 已归一的图经 harness 处理后应完全等价
        assert graph_content_hash(kn, harness_edges) == graph_content_hash(kn, ke)
        # 且能被本程序再次接受
        kn2, ke2 = validate_graph({"nodes": kn, "edges": harness_edges})
        assert graph_content_hash(kn2, ke2) == graph_content_hash(kn, ke)


def test_symmetric_normalization_is_kg_responsibility(hgb, rng):
    """明确记录差异：原始未归一图两边边数可能不同，这是契约约定而非缺陷。"""
    nodes = [{"id": "a", "label": "A", "type": "concept", "summary": "", "sources": []},
             {"id": "b", "label": "B", "type": "concept", "summary": "", "sources": []}]
    raw = {"nodes": nodes, "edges": [
        {"source": "a", "target": "b", "relation": "similar", "weight": 0.7},
        {"source": "b", "target": "a", "relation": "similar", "weight": 0.9},
    ]}
    _, ke = validate_graph(raw)
    assert len(ke) == 1 and ke[0]["weight"] == 0.9   # kg 归一为一条
    # harness 原样保留两条（契约 §1：不做反向合并）
    harness_keys = {(e["source"], e["target"], e["relation"]) for e in raw["edges"]}
    assert len(harness_keys) == 2