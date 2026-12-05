"""图索引：networkx 多重图 + 派生结构（章节表、枢纽罚、先修邻接）。

契约图保持原样；无向化、hub_pen 等派生数据只在本层，不回写 harness。
"""
from __future__ import annotations

import math
from collections import defaultdict

import networkx as nx

from .contract import (SYMMETRIC_RELATIONS, norm_label,
                       validate_graph, graph_content_hash)


class GraphIndex:
    """一个会话一张图。节点用契约 id，另建 label→id 稳定映射。"""

    def __init__(self, session_id: str, nodes: list[dict], edges: list[dict],
                 book: dict | None = None):
        self.session_id = session_id
        # book 必须是映射：非 dict（如字符串）会让下游 {**g.book, ...} 抛 TypeError，
        # 表现为 PUT 返回 200 但随后 GET /chapters 500。此处收敛为空 dict。
        self.book = book if isinstance(book, dict) else {}
        self.nodes: dict[str, dict] = {n["id"]: n for n in nodes}
        self.edges: list[dict] = list(edges)
        self.label_to_id: dict[str, str] = {norm_label(n["label"]): n["id"] for n in nodes}
        self.content_hash = graph_content_hash(nodes, edges)

        # 无向多重图：对称关系与有向关系都建无向通道供扩散；方向信息保留在边属性里
        self.g = nx.MultiGraph()
        for n in nodes:
            self.g.add_node(n["id"])
        # 有向邻接（原始方向），用于先修闭包与教学排序
        self.prereq_of: dict[str, list[tuple[str, float]]] = defaultdict(list)   # v -> [(先修, weight)]
        self.dependents_of: dict[str, list[tuple[str, float]]] = defaultdict(list)
        self.contains_parent: dict[str, list[tuple[str, float]]] = defaultdict(list)
        self.applies_targets: dict[str, list[tuple[str, float]]] = defaultdict(list)

        for e in edges:
            s, t, rel, w = e["source"], e["target"], e["relation"], e["weight"]
            self.g.add_edge(s, t, relation=rel, weight=w, evidence=e.get("evidence", ""),
                            directed=rel not in SYMMETRIC_RELATIONS,
                            orig_source=s, orig_target=t)
            if rel == "prerequisite":
                self.prereq_of[t].append((s, w))
                self.dependents_of[s].append((t, w))
            elif rel == "contains":
                # 契约方向：source 是 target 的组成部分，整体在 target
                self.contains_parent[s].append((t, w))
            elif rel == "applies":
                self.applies_targets[s].append((t, w))

        self.chapters: dict[int, list[str]] = defaultdict(list)
        for nid, n in self.nodes.items():
            seen = set()
            for src in n.get("sources") or []:
                ch = src.get("chapter")
                # bool 是 int 的子类，True 会被当成第 1 章；显式排除
                if isinstance(ch, bool) or not isinstance(ch, int):
                    continue
                if ch not in seen:
                    seen.add(ch)
                    self.chapters[ch].append(nid)

        self._hub_cache: dict[str, float] | None = None
        self._full_anc: dict[str, set[str]] | None = None
        self._full_scc: tuple[dict[str, int], list[list[str]]] | None = None

    # ---------- 基础查询 ----------

    def resolve(self, ref: str) -> str | None:
        """按 id 或 label（规范化）解析节点。"""
        if ref in self.nodes:
            return ref
        return self.label_to_id.get(norm_label(ref))

    def degree(self, nid: str) -> int:
        return self.g.degree(nid) if nid in self.g else 0

    def neighbors(self, nid: str):
        if nid not in self.g:
            return
        for other in self.g.neighbors(nid):
            for key, data in self.g[nid][other].items():
                yield other, data

    def edge_bundle(self, a: str, b: str) -> list[dict]:
        """两点间全部边（平行边不合并）——教学建议读完整边束。"""
        if a not in self.g or b not in self.g or not self.g.has_edge(a, b):
            return []
        return [dict(d) for d in self.g[a][b].values()]

    # ---------- 枢纽罚（加权聚类 + 密度自适应 + 饱和） ----------

    def weighted_clustering(self, nid: str) -> float:
        """加权局部聚类系数：三角形强度取 (w_ij·w_jk·w_ik)^(1/3)。

        无权版会把"叶子间只有弱 relates"的星型枢纽误判为紧密簇；加权可区分。
        平行边取最强档参与计算。
        """
        nbrs = list(self.g.neighbors(nid)) if nid in self.g else []
        k = len(nbrs)
        if k < 2:
            return 0.0

        def strongest(a: str, b: str) -> float:
            if not self.g.has_edge(a, b):
                return 0.0
            return max(d["weight"] for d in self.g[a][b].values())

        total = 0.0
        for i in range(k):
            for j in range(i + 1, k):
                wjk = strongest(nbrs[i], nbrs[j])
                if wjk > 0:
                    total += math.cbrt(strongest(nid, nbrs[i]) * wjk * strongest(nid, nbrs[j]))
        return total / (k * (k - 1) / 2)

    #: 加权聚类达到此值即视为紧密知识簇，完全豁免枢纽罚
    CLUSTER_EXEMPT = 0.6

    def hub_penalties(self, lam: float = 1.5) -> dict[str, float]:
        """pen = 1 + λ·h/(1+h)，h = 相对度数分位 × 聚类门控，上界 1+λ。

        分位数使稀疏/稠密图尺度自动对齐；饱和封顶避免把合法教学骨架封死。
        门控 max(0, 1 − Cw/CLUSTER_EXEMPT) 让高聚类**完全豁免**而非仅减轻：
        单纯乘 (1−Cw) 时，度数略高于中位的紧密簇仍会被误罚（实测 pen=1.10）。
        线性门控相比硬阈值无跳变，半紧密簇仍保留轻微罚，更稳健。
        """
        if self._hub_cache is not None:
            return self._hub_cache
        ids = list(self.nodes)
        if not ids:
            self._hub_cache = {}
            return self._hub_cache
        degs = sorted(self.degree(n) for n in ids)
        p50 = degs[int(0.5 * (len(degs) - 1))]
        p90 = degs[int(0.9 * (len(degs) - 1))]
        span = p90 - p50 + 1
        out: dict[str, float] = {}
        for nid in ids:
            z = max(0.0, (self.degree(nid) - p50) / span)
            gate = max(0.0, 1.0 - self.weighted_clustering(nid) / self.CLUSTER_EXEMPT)
            h = z * gate
            out[nid] = 1.0 + lam * h / (1.0 + h)
        self._hub_cache = out
        return out

    # ---------- 先修闭包 ----------

    def hard_prereqs(self, nid: str) -> list[str]:
        return [p for p, w in self.prereq_of.get(nid, []) if w >= 1.0]

    def soft_prereqs(self, nid: str) -> list[str]:
        return [p for p, w in self.prereq_of.get(nid, []) if w < 1.0]

    def prereq_closure(self, seeds: list[str], mastery_of, limit: int,
                       include_soft: bool = False) -> tuple[list[str], list[str]]:
        """AND-闭包：递归收集未掌握的硬先修（与距离正交）。

        Dijkstra 是 OR 语义会绕过未掌握先修，必须独立做这件事保证可学性。
        返回 (入选先修, 因上限被截断的)。已掌握先修不入链，改作回顾提示。

        达到上限后**仍继续遍历**：否则更深的缺口既不入链也不出现在 truncated，
        用户完全看不到"还差多少"，链首可能根本学不动（实测长链 251/300 例丢失）。
        """
        picked: list[str] = []
        seen = set(seeds)
        queue = list(seeds)
        truncated: list[str] = []
        while queue:
            cur = queue.pop(0)
            pres = self.hard_prereqs(cur) + (self.soft_prereqs(cur) if include_soft else [])
            for p in pres:
                if p in seen:
                    continue
                seen.add(p)
                # 无论是否入选都继续穿透：已掌握节点自身的先修可能仍未掌握；
                # 超上限的节点其后代同样是真实缺口，必须报告。
                queue.append(p)
                if mastery_of(p) >= 0.75:
                    continue
                if len(picked) >= limit:
                    if p not in truncated:
                        truncated.append(p)
                    continue
                picked.append(p)
        return picked, truncated

    def hard_ancestors(self, ids) -> dict[str, set[str]]:
        """链内硬先修的**传递闭包**（必须先于 v 的全部节点）。

        用不动点迭代而非带 stack 截断的递归 memo：后者在先修环上会把
        部分祖先算漏（实测 500 例 DAG 无碍，但含环图漏算导致软重排制造倒序），
        且深链有 RecursionError 风险。

        **语义提醒**：环上节点的结果会**包含自身**（不动点沿环传播回自己），
        与 networkx.ancestors 不同。判"是否同环"必须用**互为祖先**
        （`a in anc[b] and b in anc[a]`）；只看单向包含会把下游误判成环成员。
        所有调用点均已按此处理。
        """
        idset = set(ids)
        reach: dict[str, set[str]] = {
            v: {p for p, w in self.prereq_of.get(v, []) if p in idset and w >= 1.0}
            for v in idset
        }
        changed = True
        while changed:
            changed = False
            for v in idset:
                acc = reach[v]
                before = len(acc)
                for p in list(acc):
                    acc |= reach.get(p, set())
                if len(acc) != before:
                    changed = True
        return reach

    def full_hard_ancestors(self) -> dict[str, set[str]]:
        """**全图**硬先修传递闭包（缓存，图构建后不可变）。

        必须用全图而非候选集：先修路径可能经过未入选的中间节点
        （如被 max_closure 截断），此时候选集内闭包看不到 c0→c2 的关系，
        缩点后两者无约束，根基础会被排到其后代之后（实测纯链 120/200 例）。
        """
        if self._full_anc is None:
            self._full_anc = self.hard_ancestors(list(self.nodes))
        return self._full_anc

    def full_hard_scc(self) -> tuple[dict[str, int], list[list[str]]]:
        """全图硬先修强连通分量（缓存）。缩点必须用全图分量号，
        否则候选集内互达的两点会被分到不同分量而形成缩点环。
        """
        if self._full_scc is None:
            self._full_scc = self.hard_scc(list(self.nodes))
        return self._full_scc

    def hard_scc(self, ids) -> tuple[dict[str, int], list[list[str]]]:
        """硬先修子图的强连通分量（迭代 Tarjan，无递归深度风险）。

        返回 (节点→分量号, 分量列表)。size>1 的分量即真正的先修环；
        同分量内的先后关系无法全部满足（环的本质），跨分量则必须严格有序。
        用于成链时"缩点拓扑"：先按分量定序，再在分量内按优先级排，
        避免把有先修缺口的非环点当环成员强行提前。
        """
        idset = set(ids)
        adj: dict[str, list[str]] = {}
        for v in idset:
            adj[v] = [p for p, w in self.prereq_of.get(v, [])
                      if p in idset and w >= 1.0 and p != v]
        # adj[v] 是 v 的先修（v 依赖它们）。Tarjan 沿依赖方向走即可，
        # SCC 与方向无关（正反图的强连通分量相同）。
        index: dict[str, int] = {}
        low: dict[str, int] = {}
        onstack: set[str] = set()
        stack: list[str] = []
        comp_of: dict[str, int] = {}
        comps: list[list[str]] = []
        counter = 0
        for root in ids:
            if root in index:
                continue
            work = [(root, iter(adj.get(root, ())))]
            index[root] = low[root] = counter
            counter += 1
            stack.append(root)
            onstack.add(root)
            while work:
                v, it = work[-1]
                advanced = False
                for w in it:
                    if w not in index:
                        index[w] = low[w] = counter
                        counter += 1
                        stack.append(w)
                        onstack.add(w)
                        work.append((w, iter(adj.get(w, ()))))
                        advanced = True
                        break
                    if w in onstack:
                        low[v] = min(low[v], index[w])
                if advanced:
                    continue
                work.pop()
                if work:
                    pv = work[-1][0]
                    low[pv] = min(low[pv], low[v])
                if low[v] == index[v]:
                    comp: list[str] = []
                    while True:
                        w = stack.pop()
                        onstack.discard(w)
                        comp_of[w] = len(comps)
                        comp.append(w)
                        if w == v:
                            break
                    comps.append(comp)
        return comp_of, comps

    def earliest_unlearned_entry(self, nid: str, mastery_of) -> str | None:
        """沿先修链回溯到最早的未掌握端点——供 future_entry 提示。"""
        best = None
        best_depth = -1
        stack = [(nid, 0)]
        seen = set()
        while stack:
            cur, depth = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            if mastery_of(cur) < 0.75 and depth > best_depth:
                best, best_depth = cur, depth
            for p in self.hard_prereqs(cur):
                stack.append((p, depth + 1))
        return best

    # ---------- 序列化 ----------

    def to_contract(self) -> dict:
        return {"status": "done", "book": self.book,
                "nodes": list(self.nodes.values()), "edges": self.edges}

    def chapter_list(self) -> list[dict]:
        return [{"chapter": ch, "node_count": len(ids), "node_ids": list(ids)}
                for ch, ids in sorted(self.chapters.items())]


def build_index(session_id: str, payload: dict) -> GraphIndex:
    nodes, edges = validate_graph(payload)
    return GraphIndex(session_id, nodes, edges, payload.get("book"))