"""随机样本生成器：书籍/图/标注，覆盖多种结构与边界。不使用专用固定样本。"""
from __future__ import annotations

import random

import pytest

RELATIONS = ["prerequisite", "contains", "applies", "similar", "contrast_value", "relates"]
DIRECTED = {"prerequisite", "contains", "applies"}
NODE_TYPES = ["concept", "definition", "example", "theorem", "method", "other"]
CJK = "知识梳理可视化讲解算法图谱结构关联检索教学顺序掌握复习生僻"


@pytest.fixture
def rng():
    return random.Random()


def rand_label(rng: random.Random, i: int) -> str:
    style = rng.randrange(4)
    if style == 0:
        return f"概念{i}"
    if style == 1:
        return f"Term-{i}"
    if style == 2:
        return "".join(rng.choice(CJK) for _ in range(rng.randint(2, 6))) + str(i)
    return f"  Mixed Case {i}  "   # 带空白，检验身份归一


def rand_weight(rng: random.Random, rel: str, *, messy: bool = False):
    legal = (0.5, 1.0) if rel in DIRECTED else (0.1, 0.3, 0.5, 0.7, 0.9)
    if not messy:
        return rng.choice(legal)
    return rng.choice([*legal, 0.0, 1.7, -3.0, float("nan"), float("inf"), None, "x", 0.62])


def rand_graph(rng: random.Random, *, n: int | None = None, density: float | None = None,
               messy: bool = False, chapters: int | None = None,
               allow_dup: bool = True, allow_self: bool = False) -> dict:
    """随机契约图。messy=True 时注入非法档位/未知关系/旧枚举。"""
    n = n if n is not None else rng.randint(3, 60)
    nch = chapters if chapters is not None else rng.randint(1, 8)
    density = density if density is not None else rng.uniform(0.5, 4.0)
    nodes = []
    used_labels: set[str] = set()
    for i in range(n):
        label = rand_label(rng, i)
        while label.strip().lower() in used_labels:
            label = f"{label}_{i}"
        used_labels.add(label.strip().lower())
        srcs = []
        for _ in range(rng.randint(1, 3)):
            ch = rng.randint(1, nch)
            srcs.append({"chapter": ch, "chunk_id": f"c{ch}-{rng.randint(1, 5)}"})
        nodes.append({"id": f"n{i}", "label": label,
                      "type": rng.choice(NODE_TYPES) if not messy else rng.choice(NODE_TYPES + ["bogus"]),
                      "summary": "".join(rng.choice(CJK) for _ in range(rng.randint(0, 40))),
                      "sources": srcs})
    edges = []
    seen = set()
    for _ in range(int(n * density)):
        a, b = rng.randrange(n), rng.randrange(n)
        if a == b and not allow_self:
            continue
        rel = rng.choice(RELATIONS)
        if messy and rng.random() < 0.15:
            rel = rng.choice(["contrasts", "unknown_rel", ""])
        key = (a, b, rel)
        if key in seen and not allow_dup:
            continue
        seen.add(key)
        e = {"source": f"n{a}", "target": f"n{b}", "relation": rel,
             "weight": rand_weight(rng, rel if rel in RELATIONS else "relates", messy=messy)}
        if rng.random() < 0.7:
            e["evidence"] = "".join(rng.choice(CJK) for _ in range(rng.randint(1, 20)))
        edges.append(e)
    return {"book": {"title": f"书{rng.randint(1, 999)}", "session_id": "s"}, "nodes": nodes, "edges": edges}


def rand_chain_graph(rng: random.Random, depth: int | None = None) -> dict:
    """保证含一条硬先修链的随机图（用于检验闭包与定序）。"""
    depth = depth if depth is not None else rng.randint(3, 8)
    nodes = [{"id": f"c{i}", "label": f"链节点{i}", "type": "concept",
              "summary": f"第{i}层", "sources": [{"chapter": 1 + i // 3, "chunk_id": f"c{1+i//3}-1"}]}
             for i in range(depth)]
    edges = [{"source": f"c{i}", "target": f"c{i+1}", "relation": "prerequisite", "weight": 1.0}
             for i in range(depth - 1)]
    extra = rand_graph(rng, n=rng.randint(2, 10))
    offset = depth
    for nd in extra["nodes"]:
        nd["id"] = f"x{nd['id']}"
        nodes.append(nd)
    for e in extra["edges"]:
        e["source"] = f"x{e['source']}"
        e["target"] = f"x{e['target']}"
        edges.append(e)
    # 把额外节点挂到链上，制造分支
    for i in range(offset, len(nodes)):
        if rng.random() < 0.5:
            j = rng.randrange(depth)
            edges.append({"source": f"c{j}", "target": nodes[i]["id"],
                          "relation": rng.choice(RELATIONS),
                          "weight": rand_weight(rng, "similar")})
    return {"nodes": nodes, "edges": edges}


async def rand_annotations(rng: random.Random, ann, sid: str, labels: list[str],
                           coverage: float = 0.5) -> None:
    for label in labels:
        if rng.random() > coverage:
            continue
        kw = {}
        if rng.random() < 0.8:
            kw["mastery"] = rng.choice([0.0, 0.25, 0.5, 0.75, 1.0])
        if rng.random() < 0.5:
            kw["review_value"] = rng.choice([0.1, 0.3, 0.5, 0.7, 0.9])
        if rng.random() < 0.5:
            kw["rarity"] = rng.choice([0.1, 0.3, 0.5, 0.7, 0.9])
        if rng.random() < 0.4:
            kw["quality"] = rng.randint(0, 5)
        if kw:
            await ann.annotate(sid, label, **kw)