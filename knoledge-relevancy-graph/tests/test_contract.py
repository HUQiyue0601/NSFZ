"""契约层与存储层随机样本测试。"""
from __future__ import annotations

import asyncio
import math
import random

import pytest

from kgraph.contract import (RELATION_WEIGHTS, ContractError, canonical_edge_key,
                             graph_content_hash, norm_label, normalize_relation,
                             normalize_weight, snap_level, validate_graph,
                             MASTERY_LEVELS, VALUE_LEVELS)
from kgraph.storage import JsonStore

from conftest import rand_graph, rand_weight, RELATIONS


def test_normalize_weight_always_legal(rng):
    for _ in range(300):
        rel = rng.choice(RELATIONS)
        raw = rand_weight(rng, rel, messy=True)
        w = normalize_weight(rel, raw)
        assert w in RELATION_WEIGHTS[rel], (rel, raw, w)


def test_normalize_weight_edge_cases():
    assert normalize_weight("prerequisite", None) == 1.0   # 二档中间取索引1
    assert normalize_weight("similar", float("nan")) == 0.5
    assert normalize_weight("similar", float("inf")) == 0.9
    assert normalize_weight("similar", float("-inf")) == 0.1
    assert normalize_weight("unknown_rel", 0.7) == 0.5


def test_snap_level_random(rng):
    for _ in range(200):
        levels = rng.choice([MASTERY_LEVELS, VALUE_LEVELS])
        raw = rng.choice([None, "x", float("nan"), float("inf"), rng.uniform(-2, 3)])
        v = snap_level(raw, levels, default=None)
        assert v is None or v in levels


def test_relation_alias_and_unknown(rng):
    assert normalize_relation("contrasts") == "contrast_value"
    for _ in range(100):
        s = "".join(rng.choice("abcdefg_") for _ in range(rng.randint(0, 10)))
        assert normalize_relation(s) in RELATION_WEIGHTS


def test_symmetric_canonicalization(rng):
    for _ in range(200):
        a, b = f"n{rng.randrange(50)}", f"n{rng.randrange(50)}"
        for rel in ("similar", "contrast_value", "relates"):
            k1 = canonical_edge_key(a, b, rel)
            k2 = canonical_edge_key(b, a, rel)
            assert k1 == k2, (a, b, rel)
        for rel in ("prerequisite", "contains", "applies"):
            if a != b:
                assert canonical_edge_key(a, b, rel) != canonical_edge_key(b, a, rel)


def test_validate_accepts_random_graphs(rng):
    for _ in range(60):
        payload = rand_graph(rng, messy=True)
        nodes, edges = validate_graph(payload)
        assert len(nodes) == len(payload["nodes"])
        ids = {n["id"] for n in nodes}
        for e in edges:
            assert e["source"] in ids and e["target"] in ids
            assert e["source"] != e["target"]
            assert e["relation"] in RELATION_WEIGHTS
            assert e["weight"] in RELATION_WEIGHTS[e["relation"]]
        keys = [(e["source"], e["target"], e["relation"]) for e in edges]
        assert len(keys) == len(set(keys)), "同键应去重"


def test_validate_rejects_bad_structures(rng):
    with pytest.raises(ContractError):
        validate_graph({"nodes": [], "edges": []})
    with pytest.raises(ContractError):
        validate_graph({"nodes": [{"id": "a", "label": "A"}],
                        "edges": [{"source": "a", "target": "ghost", "relation": "relates"}]})
    with pytest.raises(ContractError):
        validate_graph({"nodes": [{"id": "a", "label": "A"}, {"id": "a", "label": "B"}], "edges": []})
    with pytest.raises(ContractError):
        validate_graph({"nodes": [{"id": "a", "label": "X"}, {"id": "b", "label": " x "}], "edges": []})


def test_dedup_keeps_highest_and_backfills_evidence(rng):
    for _ in range(80):
        rel = rng.choice(["similar", "contrast_value", "relates"])
        lo, hi = 0.1, 0.9
        payload = {"nodes": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}],
                   "edges": [
                       {"source": "a", "target": "b", "relation": rel, "weight": hi},
                       {"source": "b", "target": "a", "relation": rel, "weight": lo, "evidence": "依据"},
                   ]}
        _, edges = validate_graph(payload)
        assert len(edges) == 1
        assert edges[0]["weight"] == hi
        assert edges[0]["evidence"] == "依据", "胜者缺 evidence 应从败者回填"


def test_content_hash_order_and_meta_invariant(rng):
    for _ in range(50):
        payload = rand_graph(rng)
        nodes, edges = validate_graph(payload)
        h1 = graph_content_hash(nodes, edges)
        rn, re = list(reversed(nodes)), list(reversed(edges))
        assert graph_content_hash(rn, re) == h1
        assert graph_content_hash(nodes, edges) == h1
    # 语义变化必须改变指纹
    payload = rand_graph(rng, n=5)
    nodes, edges = validate_graph(payload)
    if edges:
        e2 = [dict(e) for e in edges]
        e2[0]["weight"] = RELATION_WEIGHTS[e2[0]["relation"]][0]
        if e2[0]["weight"] != edges[0]["weight"]:
            assert graph_content_hash(nodes, e2) != graph_content_hash(nodes, edges)


def test_norm_label_stability(rng):
    for _ in range(100):
        base = "".join(rng.choice("AbC知识 ") for _ in range(rng.randint(1, 12)))
        assert norm_label(base) == norm_label("  " + base.upper() + "  ")


@pytest.mark.asyncio
async def test_jsonstore_roundtrip_random(tmp_path, rng):
    store = JsonStore(tmp_path)
    payload = {"items": [rng.random() for _ in range(rng.randint(1, 40))],
               "text": "".join(rng.choice("知识图谱abc") for _ in range(50)),
               "n": rng.randint(0, 10**9)}
    await store.save("ns", payload)
    assert await JsonStore(tmp_path).load("ns") == payload
    await store.delete("ns")
    assert await JsonStore(tmp_path).load("ns", default=None) is None


@pytest.mark.asyncio
async def test_jsonstore_concurrent_writes(tmp_path, rng):
    store = JsonStore(tmp_path)

    async def writer(i):
        for j in range(8):
            await store.save("shared", {"w": i, "seq": j, "pad": rng.random()})

    await asyncio.gather(*[writer(i) for i in range(6)])
    data = await JsonStore(tmp_path).load("shared")
    assert data["w"] in range(6) and data["seq"] in range(8)


@pytest.mark.asyncio
async def test_jsonstore_namespace_isolation(tmp_path, rng):
    store = JsonStore(tmp_path)
    names = [f"s-{i}" for i in range(10)]
    for nm in names:
        await store.save(nm, {"who": nm, "v": rng.random()})
    fresh = JsonStore(tmp_path)
    for nm in names:
        assert (await fresh.load(nm))["who"] == nm