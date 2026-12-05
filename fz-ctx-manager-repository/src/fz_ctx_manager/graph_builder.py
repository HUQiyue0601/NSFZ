"""全书知识连通图构建：异步任务，逐章模型抽取知识点/关系 → 汇总去重 → 标准 JSON。

产物契约见 docs/外部对接契约.md。图算法在外部程序，这里只负责编排+抽取。
"""
from __future__ import annotations

import asyncio
import json
import math
import re
import time
import uuid
from dataclasses import dataclass, field

from .models import ModelRegistry
from .sessions import SessionManager

EXTRACT_PROMPT = """从下面的书籍章节中抽取知识点与关系，输出严格 JSON（不要 markdown 代码块）：
{"nodes":[{"key":"简短唯一英文或拼音标识","label":"知识点名","type":"concept|definition|example|theorem|method|other","summary":"一句话解释"}],
 "edges":[{"source":"节点key","target":"节点key","relation":"prerequisite|contains|contrast_value|applies|similar|relates","weight":档位值,"evidence":"原文依据短句"}]}
要求：只抽取本章节确有内容的知识点；每章 3-15 个节点为宜；edges 的 source/target 必须是本次输出的节点 key。

【weight 打分标准——严格按关系类型查表取档，禁止自由打分】
不同书籍/章节必须使用同一把尺子。先判定关系类型，再按该类型的档位定义选最接近的一档；拿不准时选中间档，不要发明新数值。

■ prerequisite（先修依赖）：只允许 1.0 或 0.5（方向：source=A 是 target=B 的先修）
  1.0 = 硬依赖：不掌握 A 就无法理解 B。例：不懂"极限"就学不了"导数"；不懂"指针"就学不了"C语言链表"。
  0.5 = 软依赖：先学 A 会明显更顺，但跳过也能学会 B。例：先学"概率史"再学"贝叶斯公式"更顺但非必需。
  无依赖关系则不要建 prerequisite 边。

■ contains（包含/组成）：只允许 1.0 或 0.5（方向：source=A 是 target=B 的组成部分，整体在 target）
  1.0 = 直接组成：A 是 B 的定义性组成部分。例："词法分析"是"编译流程"的阶段；"三权分立"含"立法权"。
  0.5 = 松散归属：A 属于 B 的范畴但非核心构件。例："轶事"归属于"某历史时期"。

■ applies（应用）：只允许 1.0 或 0.5（方向：source=A 被应用于 target=B）
  1.0 = 直接应用：B 是 A 的直接用例/实例化。例："牛顿第二定律"应用于"斜面滑块受力分析"。
  0.5 = 间接启发：A 的思想可迁移到 B 但非直接套用。例："分治思想"启发"地图着色启发式"。

■ similar（知识相似度）：五档 0.1 / 0.3 / 0.5 / 0.7 / 0.9
  衡量两个知识点本身有多像（结构/机制/表述），与是否值得对比无关。
  0.9 = 近乎同构：仅符号/术语/适用域之差。例：实数"转置"与复数"共轭转置"；"栈"与"单调栈"。
  0.7 = 同族变体：共享核心机制但有实质改动。例："梯度下降"与"随机梯度下降"。
  0.5 = 同领域同角色：解决同类问题但机制不同。例："快速排序"与"归并排序"。
  0.3 = 仅表面相似：名称/形式相近但本质不同。例："相关系数"与"回归系数"。
  0.1 = 几乎不像：仅有微弱类比。例："傅里叶变换"与"棱镜分光"。

■ contrast_value（对比意义大小）：五档 0.1 / 0.3 / 0.5 / 0.7 / 0.9
  衡量把两者放在一起对照讲解的教学价值：差异是否显著、是否易混淆、对照后是否豁然开朗。与相似度独立评分。
  0.9 = 极易混淆且差异关键：不对照讲几乎必错。例："转置"与"共轭转置"（只差共轭但后果迥异）；"相关"与"因果"。
  0.7 = 常见混淆点：学习者经常弄混，对照收益大。例："精确率"与"召回率"。
  0.5 = 有对照价值：差异清晰但不至于混淆。例："归纳法"与"演绎法"。
  0.3 = 对照收益有限：差异一目了然或过于琐碎。例："加法"与"乘法"。
  0.1 = 几乎无对照价值：风马牛不相及或差异不言自明。
  注意：高相似≠低对比价值。越像且差异越关键，contrast_value 反而越高。

■ relates（主题相关）：五档 0.1 / 0.3 / 0.5 / 0.7 / 0.9
  兜底类型：不属于以上任何关系时才用。衡量主题/语境关联强度。
  0.9 = 同一主题的核心搭档；0.5 = 同章节语境共现；0.1 = 仅跨领域弱联想。

【输出纪律】
- weight 只能取上述档位值（prerequisite/contains/applies 取 1.0/0.5；其余取 0.1/0.3/0.5/0.7/0.9）。
- 同一对知识点可同时有 similar 与 contrast_value 两条边（分别评分），也可再加其他类型边。
- 对称关系（similar/contrast_value/relates）每对节点只输出一条边，不要正反各输出一条。
- evidence 写原文依据短句，没有依据的关系不要编造。

章节：第{chapter}章 {title}
内容：
{text}"""

# 各关系类型允许的档位（用于校验与归一）
RELATION_WEIGHTS: dict[str, tuple[float, ...]] = {
    "prerequisite": (0.5, 1.0),
    "contains": (0.5, 1.0),
    "applies": (0.5, 1.0),
    "similar": (0.1, 0.3, 0.5, 0.7, 0.9),
    "contrast_value": (0.1, 0.3, 0.5, 0.7, 0.9),
    "relates": (0.1, 0.3, 0.5, 0.7, 0.9),
}
# 旧枚举兼容映射（contrasts → contrast_value）
_RELATION_ALIASES = {"contrasts": "contrast_value"}


def normalize_weight(relation: str, raw) -> float:
    """把模型输出归一到该关系类型的合法档位。

    - 缺失/非数值/NaN → 中间档（拿不准选中间，与 prompt 纪律一致）；
    - ±inf → 按方向截断到最高/最低档；
    - 有限值 → 最近档；距离恰好相等时取较低档（min 对升序表稳定取先者，确定性；
      浮点表示噪声可能使数学中点略偏一侧，属正常最近档行为）。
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


def _migrate_legacy_graph(data):
    """旧落盘图（v0.1：relation=contrasts、weight 恒 1.0）读取时迁移到 v0.2 定标。

    - contrasts → contrast_value（与模型输出别名映射一致）；
    - weight 按新表归一：旧 1.0 在五档类型上截断到最高档 0.9，二档类型保持 1.0。
      旧值本身无语义（恒 1.0），迁移只保证契约合法，不试图还原真实强度；
      需要可信定标时应重新发起 graph-build。
    - 迁移后同键去重取最高档、胜者缺 evidence 时回填（与新构建路径同一规则）。
    返回新 dict，不改写落盘文件（下次构建自然覆盖）。
    """
    if not isinstance(data, dict) or not isinstance(data.get("edges"), list):
        return data
    edges = []
    for e in data["edges"]:
        if not isinstance(e, dict):
            continue
        e = dict(e)
        rel = str(e.get("relation", "relates"))
        rel = _RELATION_ALIASES.get(rel, rel)
        if rel not in RELATION_WEIGHTS:
            rel = "relates"
        e["relation"] = rel
        e["weight"] = normalize_weight(rel, e.get("weight"))
        edges.append(e)
    best: dict[tuple, dict] = {}
    for e in edges:
        k = (e.get("source"), e.get("target"), e["relation"])
        cur = best.get(k)
        if cur is None or e["weight"] > cur["weight"]:
            if cur is not None and not e.get("evidence") and cur.get("evidence"):
                e = {**e, "evidence": cur["evidence"]}
            best[k] = e
        elif not cur.get("evidence") and e.get("evidence"):
            best[k] = {**cur, "evidence": e["evidence"]}
    return {**data, "edges": list(best.values())}


@dataclass
class GraphBuildTask:
    id: str
    session_id: str
    model_id: str
    status: str = "running"  # running | done | error | cancelled
    created_at: float = field(default_factory=time.time)
    progress: dict = field(default_factory=lambda: {"chapters_done": 0, "chapters_total": 0})
    error: str = ""
    result: dict | None = None
    _task: asyncio.Task | None = field(default=None, repr=False)

    def meta(self) -> dict:
        return {"id": self.id, "session_id": self.session_id, "model_id": self.model_id,
                "status": self.status, "created_at": self.created_at,
                "progress": self.progress, "error": self.error}


def _parse_json(text: str) -> dict:
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        text = text[start:end + 1]
    return json.loads(text)


class GraphBuilder:
    def __init__(self, models: ModelRegistry, sessions: SessionManager):
        self.models = models
        self.sessions = sessions
        self.tasks: dict[str, GraphBuildTask] = {}

    def start(self, session_id: str, model_id: str | None = None,
              concurrency: int = 3) -> GraphBuildTask:
        s = self.sessions.get(session_id)
        book = self.sessions.get_book(session_id)
        if book is None:
            raise RuntimeError("会话尚未导入书籍")
        mid = model_id or s.model_id or self.models.first_id()
        if mid is None:
            raise RuntimeError("没有可用模型配置")
        self.models.get(mid)  # 校验模型存在
        task = GraphBuildTask(id=f"gb-{uuid.uuid4().hex[:8]}", session_id=session_id, model_id=mid)
        task.progress["chapters_total"] = len(book.chapters)
        self.tasks[task.id] = task
        task._task = asyncio.create_task(self._execute(task, concurrency))
        s.bus.publish("graph_build.started", {"task_id": task.id, "chapters": len(book.chapters)})
        return task

    async def _execute(self, task: GraphBuildTask, concurrency: int) -> None:
        try:
            s = self.sessions.get(task.session_id)
        except KeyError:
            task.status = "error"
            task.error = "会话已删除"
            return
        book = self.sessions.get_book(task.session_id)
        if book is None:
            task.status = "error"
            task.error = "会话书籍已移除"
            return
        sem = asyncio.Semaphore(max(1, concurrency))
        all_nodes: dict[str, dict] = {}  # label 归一化 -> node
        all_edges: list[dict] = []
        lock = asyncio.Lock()

        async def do_chapter(ch) -> None:
            async with sem:
                if s.deleted or task.status != "running":
                    return
                text = "\n\n".join(book.chunks[cid].text for cid in ch.chunk_ids if cid in book.chunks)
                if not text.strip():
                    async with lock:
                        task.progress["chapters_done"] += 1
                    return
                prompt = EXTRACT_PROMPT.replace("{chapter}", str(ch.index)).replace("{title}", ch.title).replace("{text}", text[:12000])
                try:
                    resp = await self.models.chat(task.model_id, [{"role": "user", "content": prompt}],
                                                  max_tokens=3000, temperature=0.1)
                    data = _parse_json(resp["content"])
                    if not isinstance(data, dict):
                        raise ValueError("抽取结果不是 JSON 对象")
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    async with lock:
                        task.progress["chapters_done"] += 1
                        task.progress.setdefault("chapter_errors", []).append({"chapter": ch.index, "error": str(e)[:200]})
                    return
                key_to_id: dict[str, str] = {}
                async with lock:
                    nodes_raw = data.get("nodes", [])
                    edges_raw = data.get("edges", [])
                    if not isinstance(nodes_raw, list):
                        nodes_raw = []
                    if not isinstance(edges_raw, list):
                        edges_raw = []
                    for n in nodes_raw:
                        if not isinstance(n, dict):
                            continue
                        label = str(n.get("label", "")).strip()
                        if not label:
                            continue
                        norm = label.lower()
                        if norm in all_nodes:
                            node = all_nodes[norm]
                            node["sources"].append({"chapter": ch.index,
                                                    "chunk_id": ch.chunk_ids[0] if ch.chunk_ids else None})
                        else:
                            node = {
                                "id": f"n{len(all_nodes) + 1}",
                                "label": label,
                                "type": n.get("type", "concept"),
                                "summary": str(n.get("summary", ""))[:300],
                                "sources": [{"chapter": ch.index,
                                             "chunk_id": ch.chunk_ids[0] if ch.chunk_ids else None}],
                            }
                            all_nodes[norm] = node
                        key_to_id[str(n.get("key", label))] = node["id"]
                        key_to_id[label] = node["id"]
                    for e in edges_raw:
                        if not isinstance(e, dict):
                            continue
                        src = key_to_id.get(str(e.get("source", "")))
                        dst = key_to_id.get(str(e.get("target", "")))
                        if src and dst and src != dst:
                            relation = str(e.get("relation", "relates"))
                            relation = _RELATION_ALIASES.get(relation, relation)
                            if relation not in RELATION_WEIGHTS:
                                relation = "relates"
                            all_edges.append({"source": src, "target": dst,
                                              "relation": relation,
                                              "weight": normalize_weight(relation, e.get("weight")),
                                              "evidence": str(e.get("evidence", ""))[:300]})
                    task.progress["chapters_done"] += 1
                s.bus.publish("graph_build.progress", {"task_id": task.id, **task.progress})

        try:
            await asyncio.gather(*[do_chapter(ch) for ch in book.chapters])
            # 跨章去重边：同 (source,target,relation) 保留最高档（档位有序，取 max 即最强证据）。
            # 同档并列时保留先出现者；无论先后，胜者无 evidence 而败者有时回填，
            # 避免"高档但无依据"的边丢失原文佐证。
            best: dict[tuple, dict] = {}
            for e in all_edges:
                k = (e["source"], e["target"], e["relation"])
                cur = best.get(k)
                if cur is None or e["weight"] > cur["weight"]:
                    if cur is not None and not e.get("evidence") and cur.get("evidence"):
                        e = {**e, "evidence": cur["evidence"]}
                    best[k] = e
                elif not cur.get("evidence") and e.get("evidence"):
                    best[k] = {**cur, "evidence": e["evidence"]}
            edges = list(best.values())
            task.result = {
                "status": "done",
                "book": {"title": book.title, "session_id": task.session_id},
                "nodes": list(all_nodes.values()),
                "edges": edges,
            }
            task.status = "done"
            if not s.deleted:
                await self.sessions.store.save(f"graph-{task.session_id}", task.result)
                s.bus.publish("graph_build.finished", {"task_id": task.id,
                                                       "nodes": len(all_nodes), "edges": len(edges)})
        except asyncio.CancelledError:
            task.status = "cancelled"
            raise
        except Exception as e:
            task.status = "error"
            task.error = str(e)
            if not s.deleted:
                s.bus.publish("graph_build.finished", {"task_id": task.id, "error": str(e)})

    def cancel(self, task_id: str) -> bool:
        t = self.tasks.get(task_id)
        if t is None or t.status != "running" or t._task is None:
            return False
        t._task.cancel()
        return True

    async def latest_result(self, session_id: str) -> dict | None:
        for t in reversed(list(self.tasks.values())):
            if t.session_id == session_id and t.status == "done" and t.result:
                return t.result
        stored = await self.sessions.store.load(f"graph-{session_id}")
        if stored is None:
            return None
        # 旧版本落盘（contrasts / weight 恒 1.0）读取时迁移，保证对外契约一致
        return _migrate_legacy_graph(stored)