"""语义距离场：单跳代价 + Dijkstra + K-最短路多讲法。

距离不是步数：一条强边显著近于三条弱边；同跳数不同强度的路径距离可差数倍。
"""
from __future__ import annotations

import heapq
import math
from dataclasses import dataclass

from .config import AlgoParams
from .contract import SYMMETRIC_RELATIONS


def hop_cost(rel: str, weight: float, mastery_target: float, reverse: bool,
             hub_pen: float, p: AlgoParams) -> float:
    """单跳代价。

    (ε + (-ln w)/κ_rel) × terrain(m) × ρ^[逆向] × hub_pen

    ε 地板必需：w=1.0 时 -ln w = 0，否则所有硬依赖边等距、丧失区分度，
    且会产生零权环。terrain 让走向已掌握节点更便宜（认知顺路）。
    """
    kappa = p.kappa.get(rel, 0.35)
    w = min(max(weight, 1e-6), 1.0)
    base = p.eps + (-math.log(w)) / kappa
    terrain = 1.0 - p.terrain * mastery_target
    rev = p.reverse_penalty if reverse else 1.0
    return base * terrain * rev * hub_pen


@dataclass
class DistanceField:
    origin: str
    dist: dict[str, float]
    prev: dict[str, tuple[str, str, float]]   # nid -> (前驱, relation, weight)

    def path_to(self, nid: str) -> list[str]:
        if nid not in self.dist:
            return []
        out = [nid]
        cur = nid
        seen = {nid}
        while cur in self.prev:
            cur = self.prev[cur][0]
            if cur in seen:
                break
            seen.add(cur)
            out.append(cur)
        out.reverse()
        return out

    def affinity(self, nid: str, tau: float) -> float:
        d = self.dist.get(nid)
        if d is None:
            return 0.0
        return math.exp(-d / max(tau, 1e-6))


def build_field(index, origin: str, mastery_of, p: AlgoParams,
                allowed: set[str] | None = None) -> DistanceField:
    """从 origin 跑一次 Dijkstra，得到全图语义距离。

    有向关系可逆向走（用于发现先修缺口），代价乘 ρ 惩罚。
    平行边取最便宜通道求距离；完整边束留给教学建议使用。
    """
    hub = index.hub_penalties(p.hub_lambda)
    dist: dict[str, float] = {origin: 0.0}
    prev: dict[str, tuple[str, str, float]] = {}
    pq: list[tuple[float, str]] = [(0.0, origin)]
    visited: set[str] = set()
    while pq:
        d, u = heapq.heappop(pq)
        if u in visited:
            continue
        visited.add(u)
        for v, data in index.neighbors(u):
            if allowed is not None and v not in allowed:
                continue
            rel = data["relation"]
            # 有向边逆向判定：原始方向是 orig_source→orig_target
            reverse = (rel not in SYMMETRIC_RELATIONS and data.get("orig_source") == v)
            c = hop_cost(rel, data["weight"], mastery_of(v), reverse, hub.get(v, 1.0), p)
            nd = d + c
            if nd < dist.get(v, math.inf):
                dist[v] = nd
                prev[v] = (u, rel, data["weight"])
                heapq.heappush(pq, (nd, v))
    return DistanceField(origin, dist, prev)


def jaccard(a: list[str], b: list[str]) -> float:
    A, B = set(a), set(b)
    if not A or not B:
        return 0.0
    return len(A & B) / len(A | B)


def k_shortest_routes(index, origin: str, target: str, mastery_of, p: AlgoParams,
                      k: int | None = None, base: DistanceField | None = None,
                      allowed: set[str] | None = None) -> list[dict]:
    """K 条显著不同的路径（Yen 算法简化版：逐条屏蔽中间节点重跑）。

    不取 min 丢弃平行路径——保留"多种方法解决同一问题"的讲法选择。
    主链走最优路径；备选需满足 d_alt ≤ max(τ_abs, ratio×d_best)，
    且与主链 Jaccard < 阈值（避免换汤不换药）。

    绝对宽容带必需：极短主链（两条硬先修 d≈0.1）下纯比值会把所有备选判死。

    `base` 可传入同 origin/同地形已算好的距离场复用：一次检索里每环都调本函数，
    重复跑同一份 Dijkstra 是主要开销（实测 300 节点图 48 次调用中 8 次是重复基场）。

    `allowed` 是 filters 限定的节点集。备选路线必须同样受限，否则
    node_types=["concept"] 的检索会给出绕经 method 节点的讲法，违背过滤语义。
    """
    k = k or p.k_routes
    if allowed is not None and (origin not in allowed or target not in allowed):
        return []
    if base is None or base.origin != origin:
        base = build_field(index, origin, mastery_of, p, allowed=allowed)
    if target not in base.dist:
        return []
    main_path = base.path_to(target)
    if len(main_path) < 2:
        return []
    routes = [{"path": main_path, "cost": base.dist[target], "role": "primary"}]
    d_best = base.dist[target]
    bound = max(p.route_abs, p.route_ratio * d_best)

    # 依次屏蔽主链上的中间节点，逼出结构不同的替代路线
    banned: set[str] = set()
    for mid in main_path[1:-1]:
        if len(routes) >= k:
            break
        banned.add(mid)
        pool = (set(index.nodes) if allowed is None else set(allowed)) - banned
        if origin not in pool or target not in pool:
            continue
        alt_field = build_field(index, origin, mastery_of, p, allowed=pool)
        if target not in alt_field.dist:
            continue
        alt_path = alt_field.path_to(target)
        cost = alt_field.dist[target]
        if cost > bound:
            continue
        if any(jaccard(alt_path, r["path"]) >= p.route_jaccard for r in routes):
            continue
        routes.append({"path": alt_path, "cost": cost, "role": "alternate"})
    return routes


def prefer_route(index, routes: list[dict], mastery_of, readiness_of,
                 p: AlgoParams) -> dict | None:
    """在**就绪可行**的路线中，优先整体掌握度低的（探索新知）。

    先用 readiness 筛掉学不动的路线，再按平均掌握度排序——
    单纯偏好低掌握度会选出用户根本学不动的路线。
    """
    if not routes:
        return None
    feasible = []
    for r in routes:
        inner = r["path"][1:]
        if not inner:
            continue
        # 路线上除终点外的节点若就绪度过低，说明中途会卡住
        ready = min((readiness_of(n) for n in inner[:-1]), default=1.0)
        avg_m = sum(mastery_of(n) for n in inner) / len(inner)
        feasible.append({**r, "avg_mastery": avg_m, "min_readiness": ready})
    if not feasible:
        return None
    ok = [r for r in feasible if r["min_readiness"] >= 0.5]
    pool = ok or feasible
    pool.sort(key=lambda r: (r["avg_mastery"], r["cost"]))
    return pool[0]