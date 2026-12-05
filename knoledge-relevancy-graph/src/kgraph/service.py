"""服务层：会话图生命周期、筛选、标注、检索、原文片段。"""
from __future__ import annotations

import asyncio
import time

from .annotations import AnnotationStore, effective_mastery
from .config import settings
from .contract import ContractError, norm_label
from .graph_index import GraphIndex, build_index
from .harness_client import HarnessClient, HarnessError
from .retrieval import RetrievalEngine
from .scheduler import urgency, is_due
from .storage import JsonStore


def _book_meta(book: dict | None) -> tuple:
    """书身份指纹：用于判断是否需要失效目录缓存。

    不能只看 content_hash——它只覆盖 nodes/edges，换书后知识点恰好同名同边时
    hash 不变，但书名/book_id 已变，缓存必须失效。
    """
    b = book if isinstance(book, dict) else {}
    return (b.get("book_id"), b.get("title"), b.get("format"))


class Service:
    def __init__(self, store: JsonStore | None = None, harness: HarnessClient | None = None):
        self.store = store or JsonStore(settings.data_dir)
        self.harness = harness or HarnessClient()
        self.annotations = AnnotationStore(self.store)
        self.graphs: dict[str, GraphIndex] = {}
        #: 本程序推上去的产物指纹，用于识别回环
        self._own_hashes: dict[str, set[str]] = {}
        #: per-session import 锁：并发调用同一会话时只让一个去触发建图，
        #: 其余等锁后走"已有图直接复用"分支，避免重复烧 LLM 额度。
        self._import_locks: dict[str, asyncio.Lock] = {}

    def _import_lock(self, sid: str) -> asyncio.Lock:
        if sid not in self._import_locks:
            self._import_locks[sid] = asyncio.Lock()
        return self._import_locks[sid]

    async def aclose(self) -> None:
        await self.harness.aclose()

    # ---------- 图生命周期 ----------

    async def load_local(self, sid: str) -> GraphIndex | None:
        if sid in self.graphs:
            return self.graphs[sid]
        raw = await self.store.load(f"graph-{sid}")
        if not isinstance(raw, dict) or not raw:
            return None
        try:
            g = build_index(sid, raw)
        except (ContractError, KeyError, TypeError, ValueError):
            # 落盘损坏/旧格式：视为未入库，让调用方走 404 而不是 500
            return None
        self.graphs[sid] = g
        return g

    async def import_session(self, sid: str, *, force_build: bool = False,
                             push_back: bool = True, model_id: str | None = None,
                             wait: bool = True, wait_budget: float | None = None) -> dict:
        """幂等入库：拉 harness 图 → 建索引 → 标注按 label 自动保留 → 可选回写。

        wait_budget 限制工具调用内的等待时长（默认 settings.tool_wait_budget，
        小于 harness 前端工具超时）；超预算返回 building，agent 稍后重试即可。

        per-session 锁保证并发调用不会重复触发 LLM 建图。
        """
        async with self._import_lock(sid):
            return await self._import_locked(sid, force_build=force_build,
                                             push_back=push_back, model_id=model_id,
                                             wait=wait, wait_budget=wait_budget)

    async def _import_locked(self, sid: str, *, force_build: bool, push_back: bool,
                             model_id: str | None, wait: bool,
                             wait_budget: float | None) -> dict:
        try:
            res = await self.harness.fetch_graph(sid, force_build=force_build,
                                                 model_id=model_id, wait=wait,
                                                 wait_budget=wait_budget)
        except HarnessError as e:
            return {"error": str(e), "hint": "确认 harness 已启动且会话已导书"}
        if res.get("graph") is None:
            return {"session_id": sid, "imported": False, "source": res.get("source", "none"),
                    "tasks": res.get("tasks") or ([res["build_task"]] if res.get("build_task") else []),
                    "hint": "建图仍在进行（未重复发起）。稍后再次调用本工具即可，import 是幂等的"}
        payload = res["graph"]
        try:
            g = build_index(sid, payload)
        except ContractError as e:
            return {"error": f"图结构非法: {e}"}
        # 装进本地缓存**之前**复核书身份：fetch 与落盘之间用户可能已换书。
        # 若先落盘再在回写阶段才发现，会返回 imported:true 但本地是旧书图，
        # 且 push_back=False / already_ours 时根本不做复核。
        src_bid = (g.book or {}).get("book_id")
        if src_bid:
            try:
                cur = await self.harness.get_session(sid)
            except HarnessError:
                cur = None      # 取不到就不阻断（离线/降级场景）
            if isinstance(cur, dict):
                cb = cur.get("book") if isinstance(cur.get("book"), dict) else {}
                cur_bid = cb.get("id")
                if cur_bid and cur_bid != src_bid:
                    self.harness.invalidate_toc(sid)
                    return {"session_id": sid, "imported": False, "source": "stale_book",
                            "error": f"拉到的图属于旧书（{src_bid}），会话当前书为 {cur_bid}",
                            "hint": "会话已换书，请重新调用 import 以获取新书的图"}
        prev = await self.load_local(sid)
        # 图内容或**书身份/标题**变了都要失效目录缓存：content_hash 只覆盖
        # nodes/edges，换书但知识点恰好同名同边时 hash 不变，书名会停留旧值。
        if prev is None or prev.content_hash != g.content_hash or _book_meta(prev.book) != _book_meta(g.book):
            self.harness.invalidate_toc(sid)
        self.graphs[sid] = g
        await self.store.save(f"graph-{sid}", g.to_contract())
        table = await self.annotations.load(sid)
        kept = sum(1 for n in g.nodes.values() if norm_label(n["label"]) in table)

        pushed = None
        own = self._own_hashes.setdefault(sid, set())
        # 回环防护：拉回来的就是自己刚推的成品，则不再重复 PUT。
        # 除了内存记录，还比对**本地已存图的语义指纹**——进程重启后
        # _own_hashes 清空，仅靠内存集合会每次重启都多推一次（实测）。
        # g 由 payload 归一而来，harness 用同一套定标/去重规则，
        # 故"拉回的图 == 本地图"即等价于"这就是我们的产物"。
        already_ours = payload.get("origin") == "external" and (
            payload.get("content_hash") in own or payload.get("content_hash") == g.content_hash)
        # 返回前**再复核一次**并覆盖所有分支（含 push_back=False / already_ours）：
        # 第一次复核与落盘之间仍有窗口，若此时换书，本地已被旧书图覆盖。
        # 只写 pushed.error 不回滚会让 imported:true 却服务旧书，必须撤销。
        if src_bid:
            try:
                cur2 = await self.harness.get_session(sid)
            except HarnessError:
                cur2 = None
            if isinstance(cur2, dict):
                cb2 = cur2.get("book") if isinstance(cur2.get("book"), dict) else {}
                cur_bid2 = cb2.get("id")
                if cur_bid2 and cur_bid2 != src_bid:
                    self.graphs.pop(sid, None)
                    await self.store.delete(f"graph-{sid}")
                    self.harness.invalidate_toc(sid)
                    return {"session_id": sid, "imported": False, "source": "stale_book",
                            "error": f"处理期间会话已换书（{src_bid} → {cur_bid2}），已撤销本次导入",
                            "hint": "请重新调用 import 以获取新书的图"}
        if push_back and not already_ours:
            try:
                r = await self.harness.put_graph(sid, g.to_contract())
                h = r.get("content_hash")
                if h:
                    own.add(h)
                own.add(g.content_hash)
                pushed = r
            except HarnessError as e:
                pushed = {"error": str(e)}
        return {"session_id": sid, "imported": True, "source": res.get("source", "existing"),
                "nodes": len(g.nodes), "edges": len(g.edges),
                "chapters": len(g.chapters), "annotations_kept": kept,
                "replaced_previous": prev is not None and prev.content_hash != g.content_hash,
                "pushed": pushed, "skipped_push_reason": "already_ours" if already_ours else None}

    async def accept_push(self, sid: str, payload: dict) -> dict:
        """接受外部直推的图（本程序开放端点）。与 import/drop 共用会话锁，
        否则并发 drop 后 accept_push 仍会落盘，形成"磁盘有、内存无"。
        """
        async with self._import_lock(sid):
            return await self._accept_push_locked(sid, payload)

    async def _accept_push_locked(self, sid: str, payload: dict) -> dict:
        try:
            g = build_index(sid, payload)
        except ContractError as e:
            return {"error": f"图结构非法: {e}"}
        prev = self.graphs.get(sid)
        if prev is None or prev.content_hash != g.content_hash or _book_meta(prev.book) != _book_meta(g.book):
            self.harness.invalidate_toc(sid)
        self.graphs[sid] = g
        await self.store.save(f"graph-{sid}", g.to_contract())
        table = await self.annotations.load(sid)
        kept = sum(1 for n in g.nodes.values() if norm_label(n["label"]) in table)
        return {"session_id": sid, "imported": True, "source": "pushed",
                "nodes": len(g.nodes), "edges": len(g.edges),
                "content_hash": g.content_hash, "annotations_kept": kept}

    async def require(self, sid: str) -> GraphIndex:
        g = await self.load_local(sid)
        if g is None:
            raise KeyError(sid)
        return g

    async def drop(self, sid: str) -> bool:
        # 与 import 共用同一把会话锁：否则并发时 import 会在 drop 之后
        # 重新 self.graphs[sid]=g 并落盘，让已删的图"复活"。
        async with self._import_lock(sid):
            existed = sid in self.graphs or await self.store.load(f"graph-{sid}") is not None
            self.graphs.pop(sid, None)
            self._own_hashes.pop(sid, None)
            self.harness.invalidate_toc(sid)
            await self.store.delete(f"graph-{sid}")
            await self.annotations.drop_session(sid)
            return bool(existed)

    # ---------- 罗列筛选 ----------

    async def list_chapters(self, sid: str, with_harness_toc: bool = True) -> dict:
        g = await self.require(sid)
        chapters = g.chapter_list()
        toc = {}
        if with_harness_toc:
            try:
                book = await self.harness.book_toc(sid)
                # harness 返回的 book 可能不是 dict（异常响应/旧版本）：
                # 直接 .get 会抛 AttributeError → 500，这里降级忽略。
                if isinstance(book, dict):
                    toc = {"title": book.get("title"), "format": book.get("format")}
            except HarnessError:
                pass
        return {"session_id": sid, "book": {**g.book, **toc}, "chapters": chapters}

    async def list_nodes(self, sid: str, *, chapter: int | None = None,
                         node_types: list[str] | None = None,
                         mastery_min: float | None = None, mastery_max: float | None = None,
                         unannotated_only: bool = False,
                         review_value_min: float | None = None,
                         rarity_min: float | None = None,
                         due_only: bool = False, sort_by: str = "chapter",
                         limit: int = 100, offset: int = 0) -> dict:
        g = await self.require(sid)
        await self.annotations.load(sid)
        now = time.time()
        # 分页参数容错：负 limit 会让 rows[a:b] 反向切片、负 offset 从尾部取，
        # 都返回与语义不符的结果。
        try:
            limit = max(0, int(limit))
        except (TypeError, ValueError):
            limit = 100
        try:
            offset = max(0, int(offset))
        except (TypeError, ValueError):
            offset = 0
        if isinstance(node_types, str):
            node_types = [node_types]
        tset = set(node_types) if node_types else None
        rows = []
        for nid, n in g.nodes.items():
            chs = sorted({s.get("chapter") for s in n.get("sources") or []
                          if isinstance(s.get("chapter"), int)
                          and not isinstance(s.get("chapter"), bool)})
            if chapter is not None and chapter not in chs:
                continue
            if tset and n["type"] not in tset:
                continue
            a = await self.annotations.peek(sid, n["label"])
            m = a.mastery if a else None
            if unannotated_only and m is not None:
                continue
            if mastery_min is not None and effective_mastery(a) < mastery_min:
                continue
            if mastery_max is not None and effective_mastery(a) > mastery_max:
                continue
            rv = a.review_value if a and a.review_value is not None else None
            if review_value_min is not None and (rv is None or rv < review_value_min):
                continue
            ra = a.rarity if a and a.rarity is not None else None
            if rarity_min is not None and (ra is None or ra < rarity_min):
                continue
            if due_only and not is_due(a.due_at if a else None, now):
                continue
            rows.append({
                "id": nid, "label": n["label"], "type": n["type"],
                "summary": n.get("summary", ""), "chapters": chs,
                "mastery": m, "review_value": rv, "rarity": ra,
                "review_count": a.review_count if a else 0,
                "due": is_due(a.due_at if a else None, now),
                "urgency": round(urgency(m, a.due_at if a else None,
                                         a.review_count if a else 0, now), 4),
                "degree": g.degree(nid),
            })
        keymap = {
            "chapter": lambda r: (r["chapters"][0] if r["chapters"] else 10**6, r["label"]),
            "mastery": lambda r: (effective_mastery_val(r["mastery"]), r["label"]),
            "urgency": lambda r: (-r["urgency"], r["label"]),
            "review_value": lambda r: (-(r["review_value"] or 0), r["label"]),
            "rarity": lambda r: (-(r["rarity"] or 0), r["label"]),
            "label": lambda r: r["label"],
        }
        rows.sort(key=keymap.get(sort_by, keymap["chapter"]))
        total = len(rows)
        return {"session_id": sid, "total": total, "offset": offset,
                "sort_by": sort_by, "nodes": rows[offset:offset + limit]}

    # ---------- 节点 ----------

    async def get_node(self, sid: str, ref: str, with_neighbors: bool = True) -> dict:
        g = await self.require(sid)
        nid = g.resolve(ref)
        if nid is None:
            return {"error": f"节点不存在: {ref}"}
        n = g.nodes[nid]
        a = await self.annotations.peek(sid, n["label"])
        out = {"id": nid, **n, "annotation": a.public() if a else None,
               "hub_penalty": round(g.hub_penalties(settings.algo.hub_lambda).get(nid, 1.0), 4),
               "weighted_clustering": round(g.weighted_clustering(nid), 4)}
        if with_neighbors:
            nb = []
            seen = set()
            for other, data in g.neighbors(nid):
                k = (other, data["relation"])
                if k in seen:
                    continue
                seen.add(k)
                nb.append({"id": other, "label": g.nodes[other]["label"],
                           "relation": data["relation"], "weight": data["weight"],
                           "evidence": data.get("evidence", "")})
            out["neighbors"] = nb
            out["prerequisites"] = [{"id": p, "label": g.nodes[p]["label"], "weight": w}
                                    for p, w in g.prereq_of.get(nid, [])]
            out["dependents"] = [{"id": t, "label": g.nodes[t]["label"], "weight": w}
                                 for t, w in g.dependents_of.get(nid, [])]
        return out

    async def annotate(self, sid: str, ref: str, **kw) -> dict:
        g = await self.require(sid)
        nid = g.resolve(ref)
        if nid is None:
            return {"error": f"节点不存在: {ref}"}
        label = g.nodes[nid]["label"]
        a = await self.annotations.annotate(sid, label, **kw)
        return {"id": nid, "label": label, **a.public()}

    async def annotate_bulk(self, sid: str, items: list[dict]) -> dict:
        g = await self.require(sid)
        resolved = []
        for item in items:
            if not isinstance(item, dict):
                resolved.append({"error": f"批量项必须是对象: {item!r}"})
                continue
            # 工具 schema 用 node；同时兼容 node_id / label 两种写法
            ref = item.get("node") or item.get("node_id") or item.get("label")
            nid = g.resolve(str(ref)) if ref else None
            if nid is None:
                resolved.append({"error": f"节点不存在: {ref}"})
                continue
            resolved.append({**item, "label": g.nodes[nid]["label"]})
        results = await self.annotations.bulk(sid, [r for r in resolved if "error" not in r])
        errs = [r for r in resolved if "error" in r]
        return {"updated": len(results), "results": results, "errors": errs}

    # ---------- 检索 ----------

    async def retrieve(self, sid: str, origin: str, mode: str = "learn",
                       top_k: int = 8, filters: dict | None = None) -> dict:
        g = await self.require(sid)
        eng = RetrievalEngine(g, self.annotations, settings.algo)
        return await eng.search(origin, mode=mode, top_k=top_k, filters=filters)

    async def query_compat(self, sid: str, query: str, top_k: int = 8,
                           filters: dict | None = None) -> dict:
        """harness 内置 graph_query 的兼容端点：自然语言 → 节点/边/原文片段。"""
        g = await self.load_local(sid)
        if g is None:
            return {"nodes": [], "edges": [], "snippets": [],
                    "note": "本会话尚未入库图，请先调用 import_session"}
        hits = self._match_nodes(g, query, top_k, filters)
        if not hits:
            return {"nodes": [], "edges": [], "snippets": [], "query": query}
        ids = {n["id"] for n in hits}
        edges = [e for e in g.edges if e["source"] in ids and e["target"] in ids]
        snippets = await self._snippets(sid, g, hits)
        return {"nodes": hits, "edges": edges, "snippets": snippets}

    def _match_nodes(self, g: GraphIndex, query: str, top_k: int,
                     filters: dict | None) -> list[dict]:
        q = str(query or "").strip().lower()
        if not q:
            return []
        try:
            top_k = max(1, int(top_k))
        except (TypeError, ValueError):
            top_k = 8
        terms = [t for t in q.replace("，", " ").replace("、", " ").split() if t]
        flt = filters if isinstance(filters, dict) else {}
        types = flt.get("node_types")
        if isinstance(types, str):
            types = [types]
        try:
            tset = set(types) if types else None
        except TypeError:
            tset = None
        chs = flt.get("chapters")
        if isinstance(chs, (int, str)):
            chs = [chs]
        try:
            cset = set(chs) if chs else None
        except TypeError:
            cset = None
        scored = []
        for nid, n in g.nodes.items():
            if tset and n["type"] not in tset:
                continue
            if cset and not any(s.get("chapter") in cset
                                for s in n.get("sources") or []):
                continue
            label = n["label"].lower()
            summary = n.get("summary", "").lower()
            s = 0.0
            if q == label:
                s += 10.0
            elif q in label:
                s += 6.0
            elif label in q:
                s += 4.0
            for t in terms:
                if t in label:
                    s += 2.0
                if t in summary:
                    s += 1.0
            # 中文无空格：逐字符 bigram 重叠兜底
            if s == 0.0 and len(q) >= 2:
                grams = {q[i:i + 2] for i in range(len(q) - 1)}
                lgrams = {label[i:i + 2] for i in range(max(0, len(label) - 1))}
                if grams and lgrams:
                    ov = len(grams & lgrams) / len(grams)
                    s += 3.0 * ov
            if s > 0:
                scored.append((s, nid))
        scored.sort(key=lambda x: (-x[0], x[1]))
        return [g.nodes[nid] for _, nid in scored[:top_k]]

    async def _snippets(self, sid: str, g: GraphIndex, nodes: list[dict],
                        max_snippets: int = 5) -> list[dict]:
        """按节点 sources 取真实原文片段（harness v0.3 已修 chunk_id 定位）。"""
        out: list[dict] = []
        seen: set[str] = set()
        for n in nodes:
            for src in n.get("sources") or []:
                if not isinstance(src, dict):
                    continue
                cid = src.get("chunk_id")
                # 契约要求字符串；非字符串（dict/list）不可哈希会让 `in seen` 抛 TypeError
                if not isinstance(cid, str) or not cid or cid in seen:
                    continue
                seen.add(cid)
                try:
                    ch = await self.harness.get_chunk(sid, cid)
                except HarnessError:
                    continue
                text = ch.get("text", "")
                if not isinstance(text, str):
                    text = str(text or "")
                label = n["label"]
                pos = text.find(label)
                excerpt = text[max(0, pos - 150):pos + 350] if pos >= 0 else text[:400]
                out.append({"chunk_id": cid, "chapter": ch.get("chapter"),
                            "page": ch.get("page"), "text": excerpt,
                            "for_node": n["id"]})
                if len(out) >= max_snippets:
                    return out
        return out


def effective_mastery_val(m: float | None) -> float:
    return 0.5 if m is None else m