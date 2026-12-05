"""契约层：与 harness 对齐的节点/边结构、关系枚举、档位归一。

原生实现，不跨仓依赖 harness。定标基准以 docs/对接契约.md 为准；
本程序对非法档位宽容归一（最近合法档），保证旧版图也能入库。
"""
from __future__ import annotations

import hashlib
import json
import math

RELATION_WEIGHTS: dict[str, tuple[float, ...]] = {
    "prerequisite": (0.5, 1.0),
    "contains": (0.5, 1.0),
    "applies": (0.5, 1.0),
    "similar": (0.1, 0.3, 0.5, 0.7, 0.9),
    "contrast_value": (0.1, 0.3, 0.5, 0.7, 0.9),
    "relates": (0.1, 0.3, 0.5, 0.7, 0.9),
}
RELATION_ALIASES = {"contrasts": "contrast_value"}
NODE_TYPES = ("concept", "definition", "example", "theorem", "method", "other")
SYMMETRIC_RELATIONS = frozenset({"similar", "contrast_value", "relates"})

# 节点标注档位
MASTERY_LEVELS = (0.0, 0.25, 0.5, 0.75, 1.0)
VALUE_LEVELS = (0.1, 0.3, 0.5, 0.7, 0.9)
# SM-2 作答质量分档（语义经用户修订，见 docs/设计方案.md §6）
QUALITY_SEMANTICS = {
    5: "完全正确",
    4: "正确但费力",
    3: "大部分正确+少量错误",
    2: "思路基本正确但过程错误",
    1: "错误但能理解答案",
    0: "完全空白/看不懂答案",
}


def normalize_relation(raw) -> str:
    """关系名归一：去空白 + 小写 + 旧名映射；未知 → relates。

    与 label 身份同样宽容（strip().lower()），避免模型输出 "Similar" /
    " PREREQUISITE " 被静默降级为 relates 而丢失硬先修语义。
    """
    rel = str(raw or "relates").strip().lower()
    rel = RELATION_ALIASES.get(rel, rel)
    return rel if rel in RELATION_WEIGHTS else "relates"


def normalize_weight(relation: str, raw) -> float:
    """归一到该关系类型的合法档位。

    缺失/非数值/NaN → 中间档；±inf → 端点档；有限值 → 最近档（等距取较低档）。
    与 harness 同规则，保证两条来源产物语义一致。
    """
    allowed = RELATION_WEIGHTS.get(relation, (0.5,))
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return allowed[len(allowed) // 2]
    if math.isnan(v):
        return allowed[len(allowed) // 2]
    if math.isinf(v):
        return allowed[-1] if v > 0 else allowed[0]
    return min(allowed, key=lambda a: abs(a - v))


def snap_level(raw, levels: tuple[float, ...], default=None):
    """把任意输入吸附到最近合法档位；None/非法 → default。"""
    if raw is None:
        return default
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return default
    if math.isnan(v):
        return default
    if math.isinf(v):
        return levels[-1] if v > 0 else levels[0]
    return min(levels, key=lambda a: abs(a - v))


def norm_label(label: str) -> str:
    """稳定身份锚点：与 harness 跨章合并规则一致（strip + lower）。"""
    return str(label or "").strip().lower()


def canonical_edge_key(source: str, target: str, relation: str) -> tuple[str, str, str]:
    """对称关系规范化方向，使 (a,b) 与 (b,a) 视为同一条边。

    harness 明确不做反向合并，无向语义由本程序负责。
    """
    if relation in SYMMETRIC_RELATIONS and source > target:
        return (target, source, relation)
    return (source, target, relation)


def graph_content_hash(nodes: list[dict], edges: list[dict]) -> str:
    """语义指纹：与顺序、时间戳、origin 等元数据无关。

    用于识别"从 harness 拉回的图就是自己刚 PUT 上去的"，防回环。
    """
    ns = sorted(
        ([str(n.get("id", "")), str(n.get("label", "")), str(n.get("type", "")),
          str(n.get("summary", ""))] for n in nodes),
        key=lambda x: x[0],
    )
    # 排序键必须含 weight：同 (source,target,relation) 的重复边若只按前三项排，
    # 稳定排序会保留输入顺序，正反序输入得到不同指纹，防回环判据失效。
    es = sorted(
        ([str(e.get("source", "")), str(e.get("target", "")), str(e.get("relation", "")),
          float(e.get("weight", 0.0))] for e in edges),
        key=lambda x: (x[0], x[1], x[2], x[3]),
    )
    blob = json.dumps({"n": ns, "e": es}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


class ContractError(ValueError):
    """契约结构非法。"""


def validate_graph(payload: dict) -> tuple[list[dict], list[dict]]:
    """校验并归一化契约图，返回 (nodes, edges)。

    节点 id 唯一非空、label 非空；边端点必须存在；自环丢弃；
    同键（含对称方向规范化）去重取最高档，胜者缺 evidence 时回填。
    """
    if not isinstance(payload, dict):
        raise ContractError("图必须是 JSON 对象")
    nodes_raw = payload.get("nodes")
    edges_raw = payload.get("edges", [])
    if not isinstance(nodes_raw, list) or not nodes_raw:
        raise ContractError("nodes 必须是非空数组")
    if not isinstance(edges_raw, list):
        raise ContractError("edges 必须是数组")

    nodes: list[dict] = []
    ids: set[str] = set()
    labels: set[str] = set()
    for n in nodes_raw:
        if not isinstance(n, dict):
            raise ContractError("node 必须是对象")
        # null 不能当字符串接受：str(None) == "None" 会让缺字段的节点混进图，
        # 且多个 null 节点会因 id 都是 "None" 而报"重复"，错误信息误导。
        raw_id, raw_label = n.get("id"), n.get("label")
        if raw_id is None or raw_label is None:
            raise ContractError("node 的 id 与 label 不得为 null")
        if isinstance(raw_id, bool) or isinstance(raw_label, bool):
            raise ContractError("node 的 id 与 label 不得为布尔值")
        nid = str(raw_id).strip()
        label = str(raw_label).strip()
        if not nid or not label:
            raise ContractError("node 需要非空 id 与 label")
        if nid in ids:
            raise ContractError(f"节点 id 重复: {nid}")
        nl = norm_label(label)
        if nl in labels:
            raise ContractError(f"节点 label 规范化后重复: {label}")
        ids.add(nid)
        labels.add(nl)
        ntype = n.get("type", "concept")
        if not isinstance(ntype, str) or ntype not in NODE_TYPES:
            ntype = "other"
        raw_sources = n.get("sources")
        if not isinstance(raw_sources, (list, tuple)):
            raw_sources = []
        sources = []
        for src in raw_sources:
            if not isinstance(src, dict):
                continue
            ch = src.get("chapter")
            # bool 是 int 子类，True 会被下游当成第 1 章；非整数章号一律置 None
            if isinstance(ch, bool) or not isinstance(ch, int):
                ch = None
            # chunk_id 必须是字符串：dict/list 会让下游 `cid in seen` 抛
            # TypeError（unhashable）→ 500，且无法用于取原文。
            cid = src.get("chunk_id")
            if cid is not None and not isinstance(cid, str):
                cid = None
            item = {"chapter": ch, "chunk_id": cid}
            page = src.get("page")
            if page is not None:
                # NaN/inf 不是合法 JSON：落盘时 allow_nan=False 会抛 ValueError
                # → 500，且内存图已先装入（读取可见、重启消失）。此处直接丢弃。
                if isinstance(page, bool):
                    page = None
                elif isinstance(page, int):
                    pass          # 任意大整数都是合法 JSON，无需 isfinite（会 OverflowError）
                elif isinstance(page, float) and math.isfinite(page):
                    pass
                else:
                    page = None
            if page is not None:
                item["page"] = page
            if item not in sources:
                sources.append(item)
        nodes.append({"id": nid, "label": label, "type": ntype,
                      "summary": ("" if n.get("summary") is None else str(n.get("summary")))[:300], "sources": sources})

    best: dict[tuple, dict] = {}
    for e in edges_raw:
        if not isinstance(e, dict):
            raise ContractError("edge 必须是对象")
        src, dst = str(e.get("source", "")), str(e.get("target", ""))
        if src not in ids or dst not in ids:
            raise ContractError(f"边引用了不存在的节点: {src} -> {dst}")
        if src == dst:
            continue
        rel = normalize_relation(e.get("relation"))
        csrc, cdst, _ = canonical_edge_key(src, dst, rel)
        item = {"source": csrc, "target": cdst, "relation": rel,
                "weight": normalize_weight(rel, e.get("weight")),
                "evidence": ("" if e.get("evidence") is None else str(e.get("evidence")))[:300]}
        k = (csrc, cdst, rel)
        cur = best.get(k)
        if cur is None or item["weight"] > cur["weight"]:
            if cur is not None and not item["evidence"] and cur.get("evidence"):
                item["evidence"] = cur["evidence"]
            best[k] = item
        elif not cur.get("evidence") and item["evidence"]:
            best[k] = {**cur, "evidence": item["evidence"]}

    return nodes, list(best.values())