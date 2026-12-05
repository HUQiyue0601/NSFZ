"""检索引擎：距离场 → 打分 → AND闭包 → 拓扑成链 → 教学建议。

核心区别于普通图检索：readiness×gain 双因子保证"前导掌握优先、后继未掌握优先"，
先修 AND-闭包保证链的可学性（Dijkstra 的 OR 语义会绕过未掌握先修）。
"""
from __future__ import annotations

import math
import time
from collections import defaultdict
from dataclasses import dataclass

from .annotations import AnnotationStore, effective_mastery
from .config import AlgoParams
from .contract import norm_label
from .distance import build_field, k_shortest_routes, prefer_route
from .graph_index import GraphIndex
from .scheduler import urgency, is_due

MODES = ("learn", "review", "answer", "survey")

# 各 mode 的打分权重：priority / urgency / rarity / centrality
MODE_WEIGHTS = {
    "learn":  {"priority": 0.60, "urgency": 0.10, "rarity": 0.15, "centrality": 0.15},
    "review": {"priority": 0.15, "urgency": 0.65, "rarity": 0.15, "centrality": 0.05},
    "answer": {"priority": 0.45, "urgency": 0.10, "rarity": 0.10, "centrality": 0.35},
    "survey": {"priority": 0.30, "urgency": 0.10, "rarity": 0.15, "centrality": 0.45},
}
# 各 mode 的视野半径倍率（作用于 tau）
MODE_TAU_SCALE = {"learn": 1.0, "review": 1.2, "answer": 0.6, "survey": 1.8}


@dataclass
class Candidate:
    node_id: str
    score: float
    affinity: float
    distance: float
    readiness: float
    gain: float
    urgency: float
    reason: str = "scored"


class RetrievalEngine:
    def __init__(self, index: GraphIndex, annotations: AnnotationStore, params: AlgoParams):
        self.index = index
        self.annotations = annotations
        self.p = params
        self._annot: dict[str, object] = {}
        self._by_id: dict[str, object] = {}
        self._primed = False

    async def prime(self) -> None:
        table = await self.annotations.load(self.index.session_id)
        self._annot = table
        # nid → 标注 的直查表：label 归一化在热路径上被调用数万次
        # （每次 hop_cost 都要 mastery_of），预先解析省掉重复 strip/lower。
        self._by_id = {nid: table.get(norm_label(n["label"]))
                       for nid, n in self.index.nodes.items()}
        self._primed = True

    def _require_primed(self) -> None:
        # fail-fast：未 prime 时静默返回先验会产出"看似合理实则错误"的
        # readiness/mastery，比抛异常危险得多（任何绕过 search() 的调用方都会中招）。
        if not self._primed:
            raise RuntimeError("RetrievalEngine 未初始化标注：请先 await prime()（或直接用 search()）")

    def _a(self, nid: str):
        self._require_primed()
        return self._by_id.get(nid)

    def mastery_of(self, nid: str) -> float:
        return effective_mastery(self._a(nid))

    def readiness_of(self, nid: str) -> float:
        """先修掌握度的木桶值：最弱先修主导（0.7 min + 0.3 mean）。"""
        # 无先修时也要先校验 prime：早返回 1.0 会绕过守卫，
        # 让未初始化的引擎对孤点静默给出"完全就绪"的错误结论。
        self._require_primed()
        pres = self.index.prereq_of.get(nid, [])
        if not pres:
            return 1.0
        ms = [self.mastery_of(p) for p, _ in pres]
        # 硬依赖权重更高：软依赖不阻塞学习
        hard = [self.mastery_of(p) for p, w in pres if w >= 1.0]
        pool = hard or ms
        return 0.7 * min(pool) + 0.3 * (sum(pool) / len(pool))

    def centrality_of(self, nid: str, pool: set[str]) -> float:
        """候选子图内的桥接重要性（归一化度数），非全图度数。

        按**不同邻居**计数而非平行边条数：同一对节点可同时有
        prerequisite/similar/contrast_value 多条边，按条数会超过 1，
        使 score 的加权和越界、mode 权重语义失真。
        """
        if not pool:
            return 0.0
        inner = len({other for other, _ in self.index.neighbors(nid)
                     if other in pool and other != nid})
        return min(1.0, inner / max(1, len(pool) - 1))

    async def search(self, origin: str, mode: str = "learn", top_k: int = 8,
                     filters: dict | None = None, now: float | None = None) -> dict:
        await self.prime()
        now = now if now is not None else time.time()
        oid = self.index.resolve(origin)
        if oid is None:
            return {"error": f"出发点不存在: {origin}", "hint": "用 list_nodes 或 resolve 查可用节点"}
        if mode not in MODES:
            return {"error": f"未知 mode: {mode}", "modes": list(MODES)}

        allowed = self._apply_filters(filters)
        if allowed is not None and oid not in allowed:
            allowed = allowed | {oid}

        p = self.p
        tau = p.tau * MODE_TAU_SCALE[mode]
        field = build_field(self.index, oid, self.mastery_of, p, allowed=allowed)
        hub = self.index.hub_penalties(p.hub_lambda)
        weights = MODE_WEIGHTS[mode]

        pool = set(field.dist) - {oid}
        cands: list[Candidate] = []
        for nid in pool:
            m = self.mastery_of(nid)
            # 已掌握且无未掌握下游依赖的点没有教学价值，不入候选（避免链尾噪声）。
            # 有下游缺口时保留：它需要作为回顾锚点出现在先修提醒里。
            if m >= 0.75 and mode != "review":
                has_gap_below = any(
                    self.mastery_of(t) < 0.75
                    for t, _ in self.index.dependents_of.get(nid, []))
                if not has_gap_below:
                    continue
            a = self._a(nid)
            ready = self.readiness_of(nid)
            gain = 1.0 - m
            priority = (ready ** p.readiness_exp) * gain
            urg = urgency(a.mastery if a else None, a.due_at if a else None,
                          a.review_count if a else 0, now)
            rarity = (a.rarity if a and a.rarity is not None else 0.5)
            cent = self.centrality_of(nid, pool)
            aff = field.affinity(nid, tau)
            raw = (weights["priority"] * priority + weights["urgency"] * urg
                   + weights["rarity"] * rarity + weights["centrality"] * cent)
            score = aff * raw / hub.get(nid, 1.0)
            if mode == "review" and not (is_due(a.due_at if a else None, now) or m < 0.75):
                continue
            cands.append(Candidate(nid, score, aff, field.dist[nid], ready, gain, urg))

        cands.sort(key=lambda c: (-c.score, c.distance, c.node_id))
        floor = p.score_floor
        kept = [c for c in cands if c.score >= floor][:max(1, top_k)]
        # 兜底：全部低于阈值时返回最高分的最多 3 个，避免 agent 拿到空链无从下手。
        # 这是**显式降级**，必须在 order_notes 里说明，否则与"阈值截断"文档矛盾。
        below_floor_fallback = 0
        if not kept and cands:
            kept = cands[:min(3, len(cands))]
            # 记下**兜底本身**的个数：后续闭包/本体还会往 kept 里追加，
            # 用最终 len(kept) 写文案会把先修补入点也算成"最高分的 N 个"。
            below_floor_fallback = len(kept)
        # 低分点先记入 deferred，但闭包可能把其中某些点强制补进链
        # （可学性优先于分数），最终输出时再剔除已入链者，避免"既讲又推迟"。
        deferred_score = [c for c in cands if c.score < floor][:10]

        # answer 模式讲本体：出发点入链作第一环（接口文档 §1.4）。
        # 已掌握也保留——答疑要围绕本体展开，advice 会给 skippable 提示。
        # learn/survey 只铺延伸路径，出发点由 agent 自己讲。
        if mode == "answer":
            kept.insert(0, Candidate(oid, 1.0, 1.0, 0.0, self.readiness_of(oid),
                                     1.0 - self.mastery_of(oid), 0.0, reason="origin"))

        # AND-闭包：补齐未掌握硬先修（与距离正交）。
        # review 是到期复习，按设计"不补新点"，不做闭包。
        closure: list[str] = []
        truncated: list[str] = []
        if mode != "review":
            seeds = [c.node_id for c in kept] + [oid]
            include_soft = mode == "survey"
            closure, truncated = self.index.prereq_closure(
                seeds, self.mastery_of, p.max_closure, include_soft=include_soft)
            existing = {c.node_id for c in kept}
            for nid in closure:
                if nid in existing:
                    continue
                kept.append(Candidate(nid, 0.0, field.affinity(nid, tau),
                                      field.dist.get(nid, math.inf),
                                      self.readiness_of(nid), 1.0 - self.mastery_of(nid),
                                      0.0, reason="prerequisite_gap"))

        ordered, order_notes = self._order(kept, oid, mode)
        if below_floor_fallback:
            extra = len(kept) - below_floor_fallback
            tail = f"（另补入 {extra} 个先修/本体）" if extra > 0 else ""
            order_notes.insert(0,
                f"全部候选得分低于阈值 {floor}，已降级返回最高分的 {below_floor_fallback} 个{tail}；"
                f"这些点与出发点关联较弱，建议换出发点或放宽 filters")
        # _order 可能为保住答疑本体而淘汰低优先候选（带 _dropped 标记）
        full = [x for x in ordered if not x.get("_dropped")]
        full_ids = [x["node_id"] for x in full]
        chain = full[:p.max_chain]
        # answer 本体必留（接口文档 §1.4）：本体的硬先修祖先可能多于 max_chain，
        # 此时"含本体"与"链内无先修缺口"不可兼得。取**以本体结尾的连续窗口**：
        # 窗口内部顺序天然自洽，链首缺口由 order_notes + future_entry 明确告知。
        if mode == "answer" and oid in full_ids:
            end = full_ids.index(oid) + 1
            if end > p.max_chain:
                start = end - p.max_chain
                chain = full[start:end]
                order_notes.append(
                    f"答疑本体的先修链长于 max_chain（{p.max_chain}），已保留通向本体的末段；"
                    f"更早的先修见 deferred.over_chain_limit，建议先单独检索")
        elif len(full) > p.max_chain:
            # 非 answer：截断不得留下"先修被切在链外"的点。
            # 只检查**候选集内**的祖先（用全图闭包算，避免 full 子集漏判）：
            # 候选集外的缺口由 max_closure 负责，已在 closure_truncated 报告，
            # 若一并要求满足会把长链清空（实测 depth=30 时链长归零）。
            anc_all = self.index.full_hard_ancestors()
            cand_set = {c.node_id for c in kept}
            # 同 SCC 的祖先排除：环上节点互为祖先，要求它们全在链内等价于
            # "整个环都得进链"，环一大就把链清空（实测 12 节点环 chain=[]）。
            scc_of, _ = self.index.full_hard_scc()

            def self_consistent(window: list[str]) -> bool:
                wset = set(window)
                return not any(a in cand_set and a not in wset
                               and scc_of.get(a) != scc_of.get(v)
                               for v in window for a in anc_all.get(v, ()))

            # 优先**平移窗口**而非逐点删除：删除会级联（去掉尾巴上游后，
            # 其下游也失效），环+长尾场景下会把链删空（实测 cyc=5 tail=11）。
            # full 已是拓扑序，取连续窗口天然尊重先后；从头部往后找第一个自洽窗口。
            chain = full[:p.max_chain]
            if not self_consistent(full_ids[:p.max_chain]):
                found = False
                for start in range(1, len(full) - p.max_chain + 1):
                    window = full[start:start + p.max_chain]
                    if self_consistent([x["node_id"] for x in window]):
                        chain = window
                        found = True
                        order_notes.append(
                            f"前 {start} 个候选的先修不在本次链内，已从第 {start+1} 个起取链；"
                            f"更早的点见 deferred.over_chain_limit")
                        break
                if not found:
                    # 无自洽满窗（如整图一个大环）：退回逐点裁剪，但保底不清空
                    keep = list(full_ids[:p.max_chain])
                    while len(keep) > 1:
                        kset = set(keep)
                        bad = [v for v in keep
                               if any(a in cand_set and a not in kset
                                      and scc_of.get(a) != scc_of.get(v)
                                      for a in anc_all.get(v, ()))]
                        if not bad:
                            break
                        keep.remove(max(bad, key=lambda v: keep.index(v)))
                    kset = set(keep)
                    chain = [x for x in full[:p.max_chain] if x["node_id"] in kset]
                    if len(chain) < p.max_chain:
                        order_notes.append(
                            f"为避免链内出现先修缺口，{p.max_chain - len(chain)} 个名额留空"
                            f"（相关点见 deferred.over_chain_limit，建议补完先修后再检索）")
        chain_ids = {x["node_id"] for x in chain}
        overflow = [c for c in kept if c.node_id not in chain_ids]
        # 链首可学性警示：只要链首仍有链外的未掌握硬先修就明确告知，
        # 否则 agent 会照链开讲而用户学不动。
        if chain:
            head = chain[0]["node_id"]
            gap = [pp for pp, w in self.index.prereq_of.get(head, [])
                   if w >= 1.0 and pp not in chain_ids and self.mastery_of(pp) < 0.75]
            if gap:
                names = ", ".join(self.index.nodes[x]["label"] for x in gap[:3])
                entry = self.index.earliest_unlearned_entry(head, self.mastery_of)
                tip = (f"；建议先从 {self.index.nodes[entry]['label']} 起新检索"
                       if entry and entry in self.index.nodes else "")
                order_notes.append(f"链首 {self.index.nodes[head]['label']} 仍缺未掌握硬先修 {names}{tip}")

        links = []
        # 无过滤时 search 的 field 就是全图基场，可直接给 K 最短路复用，
        # 省掉每环一次重复 Dijkstra。有过滤时把 allowed 传下去，
        # 备选路线同样受限（否则会给出绕经被过滤节点的讲法）。
        base_field = field if allowed is None else None
        for i, item in enumerate(chain):
            nid = item["node_id"]
            links.append(self._build_link(nid, item, i, chain, oid, mode, now,
                                          base_field=base_field, allowed=allowed))

        # deferred 三桶必须互斥：同一点可能既低分（below_threshold）、
        # 又被闭包拉进 kept 后被链长截断（over_chain_limit）、还在 truncated 里。
        # 按"最贴近真实推迟原因"归并：闭包上限 > 链长上限 > 分数阈值。
        trunc_ids = [n for n in truncated if n not in chain_ids]
        trunc_set = set(trunc_ids)
        over_ids = [c.node_id for c in overflow if c.node_id not in trunc_set]
        over_set = set(over_ids) | trunc_set
        below_ids = [c.node_id for c in deferred_score
                     if c.node_id not in chain_ids and c.node_id not in over_set]

        return {
            "origin": self._node_brief(oid),
            "mode": mode,
            "params": {"tau": round(tau, 3), "score_floor": floor,
                       "max_chain": p.max_chain, "weights": weights},
            "chain": links,
            "closure_added": [self._node_brief(n) for n in closure],
            "deferred": {
                "below_threshold": [self._node_brief(n) for n in below_ids],
                "over_chain_limit": [self._node_brief(n) for n in over_ids],
                "closure_truncated": [self._node_brief(n) for n in trunc_ids],
            },
            "order_notes": order_notes,
            "stats": {"candidates": len(cands), "kept": len(kept), "chain": len(links)},
        }

    def _apply_filters(self, filters: dict | None) -> set[str] | None:
        if not filters or not isinstance(filters, dict):
            return None
        ids = set(self.index.nodes)
        types = filters.get("node_types")
        if isinstance(types, str):
            types = [types]
        if types:
            try:
                tset = set(types)
            except TypeError:
                tset = set()
            if tset:
                ids &= {n for n in ids if self.index.nodes[n]["type"] in tset}
        chapters = filters.get("chapters")
        if isinstance(chapters, (int, str)):
            chapters = [chapters]
        if chapters:
            try:
                cs = set(chapters)
            except TypeError:
                cs = set()
            if cs:
                ids &= {n for n in ids
                        if any(s.get("chapter") in cs
                               for s in self.index.nodes[n].get("sources") or [])}
        return ids

    def _order(self, cands: list[Candidate], origin: str, mode: str) -> tuple[list[dict], list[str]]:
        """SCC 缩点拓扑（prerequisite 硬约束）+ contains/applies 软约束 + 章节 tie-breaker。

        为什么不用朴素 Kahn + 环兜底：先修环存在时，剩余集合里既有真环成员，
        也有**被环牵连的非环成员**。按优先级"打破"会挑中 prerequisite_gap
        （rank=0）的点，而它恰恰因为有先修缺口才被补进来——其先修必然还在
        剩余集合里，于是产生非环倒序（实测 40 图 29 对、3000 例随机图 5 对）。
        改为先求强连通分量：分量之间严格拓扑，分量内部才按优先级排。
        这样非环约束全部满足，只有真环内部不可避免的部分降级。
        """
        notes: list[str] = []
        ids = [c.node_id for c in cands]
        idset = set(ids)
        by_id = {c.node_id: c for c in cands}

        def chapter_of(n: str) -> int:
            srcs = self.index.nodes[n].get("sources") or []
            chs = [s.get("chapter") for s in srcs
                   if isinstance(s.get("chapter"), int) and not isinstance(s.get("chapter"), bool)]
            return min(chs) if chs else 10**6

        def key(n: str):
            c = by_id[n]
            # 先修缺口最优先（不补就学不动），其次本体，再按分数/章节。
            rank = {"prerequisite_gap": 0, "origin": 1}.get(c.reason, 2)
            return (rank, -c.score, chapter_of(n), n)

        # answer 模式本体必须在链内（接口文档 §1.4）。它可能因分数低被
        # max_chain 截掉。这里在**候选集**层面先为本体让位：把本体及其
        # 链内硬先修祖先标为必留，其余按 key 竞争剩余名额。
        # 祖先集装不下时不做裁剪，交由 search 的"以本体结尾的窗口"处理。
        dropped: set[str] = set()
        if mode == "answer" and origin in idset and len(ids) > self.p.max_chain:
            anc = self.index.full_hard_ancestors()
            must = {origin} | {x for x in anc.get(origin, set()) if x in idset}
            if len(must) <= self.p.max_chain:
                others = sorted([n for n in ids if n not in must], key=key)
                quota = self.p.max_chain - len(must)
                dropped = set(others[quota:]) if quota < len(others) else set()
                if dropped:
                    ids = [n for n in ids if n not in dropped]
                    idset = set(ids)
                    notes.append(f"为保证答疑本体在链内，{len(dropped)} 个低优先候选移入 deferred")

        # ---- SCC 缩点拓扑（用**全图**闭包与分量）----
        # 直达边 + 候选集内闭包都不够：先修路径可能经过未入选的中间节点
        # （被 max_closure 截断），此时看不到根基础与后代的关系，
        # 根基础会被排到后代之后（实测纯链 120/200 例）。
        full_anc = self.index.full_hard_ancestors()
        full_comp_of, _ = self.index.full_hard_scc()
        # 只保留候选涉及的分量，重编号为 0..nc-1
        used = sorted({full_comp_of[v] for v in ids})
        remap = {c: i for i, c in enumerate(used)}
        comp_of = {v: remap[full_comp_of[v]] for v in ids}
        comps: list[list[str]] = [[] for _ in used]
        for v in ids:
            comps[comp_of[v]].append(v)
        nc = len(comps)
        # 分量间依赖：a 是 v 的全图传递先修 ⇒ comp(a) → comp(v)
        cadj: dict[int, set[int]] = defaultdict(set)
        cindeg = [0] * nc
        for v in ids:
            cv = comp_of[v]
            for a in full_anc.get(v, ()):
                if a not in idset or a == v:
                    continue
                ca = comp_of[a]
                if ca != cv and cv not in cadj[ca]:
                    cadj[ca].add(cv)
                    cindeg[cv] += 1
        ckey = [min(key(x) for x in comps[c]) for c in range(nc)]
        ready = sorted([c for c in range(nc) if cindeg[c] == 0], key=lambda c: ckey[c])
        out: list[str] = []
        cycle_members: set[str] = set()
        while ready:
            c = ready.pop(0)
            members = sorted(comps[c], key=key)
            if len(members) > 1:
                cycle_members.update(members)
            out.extend(members)
            newly = []
            for d in cadj[c]:
                cindeg[d] -= 1
                if cindeg[d] == 0:
                    newly.append(d)
            if newly:
                ready = sorted(ready + newly, key=lambda x: ckey[x])
        if cycle_members:
            dragged = len(ids) - len(cycle_members)
            notes.append(
                f"检测到先修环：环内 {len(cycle_members)} 个节点无法完全定序（已按优先级排列），"
                f"其余 {dragged} 个节点严格满足硬先修顺序")

        # 软约束：contains 整体先于部分；applies 理论先于用例（仅在不违反硬约束时调整）
        out = self._soft_reorder(out, notes)
        items = [{"node_id": n, "score": round(by_id[n].score, 4),
                  "reason": by_id[n].reason, "distance": round(by_id[n].distance, 4)
                  if math.isfinite(by_id[n].distance) else None} for n in out]
        # 被让位淘汰的候选也要出现在结果里，供 search 归入 deferred
        items += [{"node_id": n, "score": round(by_id[n].score, 4),
                   "reason": by_id[n].reason, "distance": round(by_id[n].distance, 4)
                   if math.isfinite(by_id[n].distance) else None, "_dropped": True}
                  for n in sorted(dropped, key=key)]
        return items, notes

    def _soft_reorder(self, order: list[str], notes: list[str]) -> list[str]:
        """contains 整体先于部分、applies 理论先于用例——都不得破坏硬先修的**传递**顺序。

        判据：把 parent 前移到 n 之前，会跨过 [pos[n], pos[parent]) 区间的节点。
        必须同时满足两条，否则放弃移动：
        1. parent 的全部硬先修祖先都已排在 n 之前（否则 parent 越过自己的先修）；
        2. 被跨过的节点都不是 parent 的硬先修**后代**（否则它们越过 parent）。
        只查其一会漏：contains/applies 与 prerequisite 反向时，n 自身可能正是
        parent 的后代；而"祖先位置"判据单独用又放过了区间内的其他后代。
        祖先/后代集用不动点闭包（hard_ancestors），在含环图上也完整。
        """
        # 用全图闭包∩order：候选集内闭包会漏掉"路径经过未入选节点"的先修关系
        full = self.index.full_hard_ancestors()
        idset = set(order)
        ancestors = {v: (full.get(v, set()) & idset) for v in idset}
        descendants: dict[str, set[str]] = {v: set() for v in idset}
        for v in idset:
            for a in ancestors[v]:
                if a in descendants:
                    descendants[a].add(v)
        # 软约束对：(应先讲的, 应后讲的)。contains 的整体在 target；
        # applies 的 source 是理论、target 是用例（设计方案 §5.8）。
        soft: dict[str, list[str]] = defaultdict(list)
        for n in order:
            for parent, _w in self.index.contains_parent.get(n, []):
                soft[n].append(parent)
            for target, _w in self.index.applies_targets.get(n, []):
                soft[target].append(n)
        def hard_bad(seq: list[str]) -> int:
            p = {x: i for i, x in enumerate(seq)}
            return sum(1 for v in seq for a in ancestors.get(v, ())
                       if a in p and a != v and p[a] > p[v]
                       and v not in ancestors.get(a, ()))

        # 先修硬倒序**修复**：输入可能自带非环硬倒序（例如上游按分数排的分量内序列）。
        # 软重排若只处理软对，就会把 "o 在 d1 前" 这类可修复的倒序留在结果里。
        # 这里把违规的先修前移到其依赖者之前，仅在不新增其他倒序时接受。
        for _ in range(max(3, len(order))):
            base = hard_bad(order)
            if base == 0:
                break
            pos = {x: i for i, x in enumerate(order)}
            improved = False
            for v in list(order):
                for a in sorted(ancestors.get(v, ())):
                    if a not in pos or a == v or pos[a] < pos[v]:
                        continue
                    if v in ancestors.get(a, ()):
                        continue      # 同 SCC，环内不可避免
                    trial = list(order)
                    trial.remove(a)
                    trial.insert(pos[v], a)
                    if hard_bad(trial) < base:
                        order = trial
                        improved = True
                        break
                if improved:
                    break
            if not improved:
                break

        changed = True
        rounds = 0
        # 轮数按规模给足：3 轮在长链上不够把软约束传播到位
        max_rounds = max(3, len(order))
        while changed and rounds < max_rounds:
            changed = False
            rounds += 1
            pos = {x: i for i, x in enumerate(order)}
            for n in list(order):
                for parent in soft.get(n, ()):
                    if parent not in pos or pos[parent] <= pos[n]:
                        continue
                    # 1) parent 的任一硬祖先仍在 n 之后（或就是 n）→ 会越过自己的先修
                    if any(a != parent and a in pos and pos[a] >= pos[n]
                           for a in ancestors.get(parent, ())):
                        continue
                    # 2) 被跨过区间内有 parent 的硬后代 → 它们会越过 parent
                    crossed = order[pos[n]:pos[parent]]
                    desc = descendants.get(parent, ())
                    if any(x in desc for x in crossed):
                        continue
                    trial = list(order)
                    trial.remove(parent)
                    trial.insert(pos[n], parent)
                    # 3) 移动后不得**新增**硬倒序。同 SCC 内的倒序不可避免，
                    #    只要求不劣化，否则会把这类输入的全部软调整都否掉。
                    if hard_bad(trial) > hard_bad(order):
                        continue
                    order = trial
                    changed = True
                    break
                if changed:
                    break
        return order

    def _node_brief(self, nid: str) -> dict:
        n = self.index.nodes.get(nid, {})
        a = self._a(nid)
        return {"id": nid, "label": n.get("label", ""), "type": n.get("type", ""),
                "mastery": a.mastery if a else None,
                "chapters": sorted({s.get("chapter") for s in n.get("sources") or []
                                    if isinstance(s.get("chapter"), int)
                                    and not isinstance(s.get("chapter"), bool)})}

    def _build_link(self, nid: str, item: dict, i: int, chain: list[dict],
                    origin: str, mode: str, now: float,
                    base_field=None, allowed: set[str] | None = None) -> dict:
        node = self.index.nodes[nid]
        a = self._a(nid)
        m = self.mastery_of(nid)
        chain_ids = [x["node_id"] for x in chain]
        advice = self._advice(nid, chain_ids, m, a, mode, now)
        routes = k_shortest_routes(self.index, origin, nid, self.mastery_of, self.p,
                                   base=base_field, allowed=allowed)
        chosen = prefer_route(self.index, routes, self.mastery_of, self.readiness_of, self.p)
        alternates = []
        if chosen:
            for r in routes:
                if r["path"] == chosen["path"]:
                    continue
                alternates.append({
                    "via": [self._node_brief(x)["label"] for x in r["path"][1:-1]],
                    "path": r["path"], "cost": round(r["cost"], 4),
                    "avg_mastery": round(sum(self.mastery_of(x) for x in r["path"][1:])
                                         / max(1, len(r["path"]) - 1), 3),
                })
        future = None
        # 判据与全局"未掌握"阈值一致（mastery<0.75），不用 readiness<0.5：
        # readiness 是 0.7·min+0.3·mean 的混合值，单个未掌握硬先修时恰为 0.5，
        # 用 <0.5 会漏掉最常见的"缺一个先修"场景（设计方案 §11.1 承诺落空）。
        missing_hard = [pp for pp, w in self.index.prereq_of.get(nid, [])
                        if w >= 1.0 and self.mastery_of(pp) < 0.75]
        if missing_hard:
            entry = self.index.earliest_unlearned_entry(nid, self.mastery_of)
            if entry and entry != nid:
                future = {"entry": self._node_brief(entry),
                          "hint": "本点先修尚未掌握，建议将来从该端点开始新的学习"}
        return {
            "step": i + 1,
            "node": self._node_brief(nid),
            "summary": node.get("summary", ""),
            "sources": node.get("sources") or [],
            "score": item["score"],
            "reason": item["reason"],
            "distance": item["distance"],
            "readiness": round(self.readiness_of(nid), 3),
            "annotation": a.public() if a else None,
            "advice": advice,
            "alternate_routes": alternates[:2],
            "future_entry": future,
        }

    def _advice(self, nid: str, chain_ids: list[str], m: float, a, mode: str,
                now: float) -> list[dict]:
        out: list[dict] = []
        chain_set = set(chain_ids)
        # 先修提醒
        missing = [p for p, w in self.index.prereq_of.get(nid, [])
                   if w >= 1.0 and self.mastery_of(p) < 0.75]
        if missing:
            out.append({"type": "prerequisite_reminder",
                        "targets": [self._node_brief(x) for x in missing[:3]],
                        "text": f"本环依赖 {', '.join(self.index.nodes[x]['label'] for x in missing[:3])}，用户尚未掌握，建议先回顾"})
        mastered_pre = [p for p, w in self.index.prereq_of.get(nid, []) if self.mastery_of(p) >= 0.75]
        if mastered_pre and not missing:
            out.append({"type": "warm_start",
                        "targets": [self._node_brief(x) for x in mastered_pre[:2]],
                        "text": f"可从已掌握的 {self.index.nodes[mastered_pre[0]]['label']} 切入建立联系"})
        # 易混淆预警 / 合并介绍：读完整边束（只遍历真实邻居，不扫全图）
        contrast, similar = [], []
        seen_other: set[str] = set()
        for other, _e in self.index.neighbors(nid):
            if other == nid or other in seen_other:
                continue
            seen_other.add(other)
            for e in self.index.edge_bundle(nid, other):
                if e["relation"] == "contrast_value" and e["weight"] >= 0.7:
                    contrast.append((other, e["weight"]))
                elif e["relation"] == "similar" and e["weight"] >= 0.7:
                    similar.append((other, e["weight"]))
        contrast.sort(key=lambda x: -x[1])
        similar.sort(key=lambda x: -x[1])
        if contrast:
            out.append({"type": "confusion_alert",
                        "targets": [self._node_brief(x) for x, _ in contrast[:2]],
                        "text": f"与 {self.index.nodes[contrast[0][0]]['label']} 极易混淆（对比价值 {contrast[0][1]}），讲完立即辨析"})
        merge = [x for x, _ in similar if x in chain_set][:3]
        if len(merge) >= 1:
            group = [nid] + merge
            out.append({"type": "merge_group",
                        "targets": [self._node_brief(x) for x in group],
                        "text": f"可与 {', '.join(self.index.nodes[x]['label'] for x in merge)} 合并介绍（高相似）"})
        # 整体先行
        parents = self.index.contains_parent.get(nid, [])
        if parents:
            out.append({"type": "whole_first",
                        "targets": [self._node_brief(p) for p, _ in parents[:2]],
                        "text": f"本点是 {self.index.nodes[parents[0][0]]['label']} 的组成部分，建议先给整体框架再拆解"})
        # 实例锚定
        apps = self.index.applies_targets.get(nid, [])
        if apps:
            out.append({"type": "instance_anchor",
                        "targets": [self._node_brief(t) for t, _ in apps[:2]],
                        "text": f"可用具体用例 {self.index.nodes[apps[0][0]]['label']} 落地讲解"})
        # 检索练习：区分"真到期"与"review 模式下未安排过复习"，文案不得混淆。
        # 旧实现对从未标注的点也说"已到复习期"，属事实错误。
        due = is_due(a.due_at if a else None, now)
        if 0.25 <= m <= 0.75:
            if due:
                out.append({"type": "retrieval_practice",
                            "text": "掌握度中等且已到复习期，建议出题检验而非重讲"})
            elif mode == "review" and (a is None or a.due_at is None):
                out.append({"type": "retrieval_practice",
                            "text": "尚未安排过复习且掌握度中等，建议出题摸底以建立复习计划"})
        # 可跳过
        if m >= 0.75 and not self.index.dependents_of.get(nid):
            out.append({"type": "skippable", "text": "用户已掌握且无下游依赖，可一句带过"})
        # 跨章呼应
        chs = sorted({s.get("chapter") for s in self.index.nodes[nid].get("sources") or []
                      if isinstance(s.get("chapter"), int)
                      and not isinstance(s.get("chapter"), bool)})
        if len(chs) > 1:
            out.append({"type": "cross_chapter", "chapters": chs,
                        "text": f"本知识点在第 {'、'.join(map(str, chs))} 章反复出现，"
                                f"是全书枢纽，建议指出前后呼应"})
        return out