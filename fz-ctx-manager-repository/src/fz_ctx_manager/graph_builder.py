"""全书知识连通图构建：异步任务，逐章模型抽取知识点/关系 → 汇总去重 → 标准 JSON。

产物契约见 docs/外部对接契约.md。图算法在外部程序，这里只负责编排+抽取。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import time
import uuid
from dataclasses import dataclass, field

from .books import looks_like_index_section
from .models import ModelRegistry
from .sessions import SessionManager
from .tokens import estimate_tokens

EXTRACT_PROMPT = """从下面的书籍章节中抽取知识点与关系，输出严格 JSON（不要 markdown 代码块）：
{"nodes":[{"key":"简短唯一英文或拼音标识","label":"知识点名","type":"concept|definition|example|theorem|method|other","summary":"简要解释","quote":"该知识点在本章原文中的依据短句（原样摘录，勿改写）"}],
 "edges":[{"source":"节点key","target":"节点key","relation":"prerequisite|contains|contrast_value|applies|similar|relates","weight":档位值,"evidence":"原文依据短句"}]}
要求：只抽取本章节明确存在的知识点，严禁虚构；请勿笼统归纳或以类别概括，也要记录细节知识点，具体的某个像“概念/定义/例子/定理/方法/特殊技巧/...”这样细节内容才算知识点；edges 的 source/target 必须是本次输出的节点 key。
nodes 的 quote 用于定位知识点真实出处：必须是本章原文中连续出现的片段（10-60字），优先选包含该知识点名称或其定义的那一句；确实找不到可省略该字段。
⚠️ 所有字段值里**不要出现英文双引号 `"`**（会把 JSON 撑破），需要引号时请用中文引号「」或直接省略；反斜杠也要避免。

【weight 打分标准——严格按关系类型查表取档，禁止自由打分】
不同书籍/章节必须使用同一把尺子。先判定关系类型，再按该类型的档位定义选最接近的一档；拿不准时选中间档，不要发明新数值。

■ prerequisite（先修依赖）：只允许 1.0 或 0.5（方向：source=A 是 target=B 的先修）
  1.0 = 硬依赖：不掌握 A 就无法理解 B。例：不懂"更高阶无穷小记号o"就学不了"佩亚诺余项"；不懂"指针"就学不了"C语言链表"。
  0.5 = 软依赖：先学 A 会明显更顺，但跳过也能学会 B。例：先学"代数基本定理"再学"复数域的线性变换有n个可重复特征值"更顺但非必需。
  无依赖关系则不要建 prerequisite 边。

■ contains（包含/组成）：只允许 1.0 或 0.5（方向：source=A 是 target=B 的组成部分，整体在 target）
  1.0 = 直接组成：A 是 B 的定义性组成部分。例："词法分析"是"编译流程"的阶段；"三权分立"含"立法权"。
  0.5 = 松散归属：A 属于 B 的范畴但非核心构件。例："王阳明轶事"归属于"王阳明生平"。

■ applies（应用）：只允许 1.0 或 0.5（方向：source=A 被应用于 target=B）
  1.0 = 直接应用：B 是 A 的直接用例/实例化。例："牛顿第二定律"应用于"斜面滑块受力分析"。
  0.5 = 间接启发：A 的思想可迁移到 B 但非直接套用。例："分治思想"启发"地图着色启发式"。

■ similar（知识相似度）：五档 0.1 / 0.3 / 0.5 / 0.7 / 0.9
  衡量两个知识点本身有多像（结构/机制/表述），与是否值得对比无关。
  0.9 = 近乎同构：仅符号/术语/适用域之差。例："栈"与"单调栈"。
  0.7 = 同族变体：共享核心机制但有实质改动。例：实数"转置"与复数"共轭转置"；"梯度下降"与"随机梯度下降"。
  0.5 = 同领域同角色：解决同类问题但机制不同。例："快速排序"与"归并排序"。
  0.3 = 仅表面相似：名称/形式相近但本质不同。例："相关系数"与"回归系数"。
  0.1 = 几乎不像：仅有微弱类比。例："傅里叶变换"与"棱镜分光"。

■ contrast_value（对比意义大小）：五档 0.1 / 0.3 / 0.5 / 0.7 / 0.9
  衡量把两者放在一起对照讲解的教学价值：差异是否显著、是否易混淆、对照后是否豁然开朗。与相似度独立评分。
  0.9 = 极易混淆且差异关键：不对照讲几乎必错。例："转置"与"共轭转置"（只差共轭但后果迥异）。
  0.7 = 常见混淆点：学习者经常弄混，对照收益大。例："精确率"与"召回率"。
  0.5 = 有对照价值：差异清晰但不至于混淆。例："归纳法"与"演绎法"。
  0.3 = 对照收益有限：差异一目了然或过于琐碎。例："加法"与"乘法"。
  0.1 = 几乎无对照价值：风马牛不相及或差异不言自明。
  注意：高相似≠低对比价值。越相像时决定区别的差异往往越关键，contrast_value 反而越高。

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


def _extract_weight_rubric() -> str:
    """从 EXTRACT_PROMPT 里切出定标表，供连结阶段复用。

    两个阶段必须用**同一把尺子**：同一段档位说明各写一份迟早漂移（历史上的
    weight 归一已经踩过一次）。所以只在 EXTRACT_PROMPT 里维护一份，这里按标记
    切出。切不出来时退化为空串——连结阶段仍能工作，只是模型少了档位说明，不阻断
    建图；`tests/test_graph_link.py` 会断言关键小节都在，结构被改会立刻失败。
    """
    start = EXTRACT_PROMPT.find("【weight 打分标准")
    end = EXTRACT_PROMPT.find("章节：第{chapter}章")
    return EXTRACT_PROMPT[start:end] if 0 <= start < end else ""


WEIGHT_RUBRIC = _extract_weight_rubric()

#: 第二阶段（全书连结）：在**已抽取的节点**上补跨章关系。
#: 第一阶段按章抽取时，prompt 明确要求 edges 端点只能是本章节点，且合并时
#: key_to_id 每章重置 —— 跨章边既提不出来也解析不了，全书图实际是各章子图的并集。
LINK_PROMPT = """下面是一本书里**已经抽取完成**的知识点。请只输出它们之间的关系边，输出严格 JSON（不要 markdown 代码块）：
{"edges":[{"source":"节点 id","target":"节点 id","relation":"prerequisite|contains|contrast_value|applies|similar|relates","weight":档位值,"evidence":"原文依据短句（没有就填空串）"}]}

要求：
- source/target 必须是【全书节点索引】里出现过的 id；**不要新建节点，也不要输出 nodes 字段**。
- 只在有把握时连边，宁缺勿滥；同一对节点的同类关系只输出一条；对称关系（similar/contrast_value/relates）不要正反各来一条。
- 重点补**跨章节**的关系——同一章内部的边在上一阶段已经抽过。跨章优先考虑 prerequisite / applies / contains。
- evidence 只在有直接依据时填写；跨章关系通常拿不到共同原文，留空字符串即可，**不要编造**。
- 所有字段值里**不要出现英文双引号 `"`**（会把 JSON 撑破），需要引号时请用中文引号「」或直接省略。

""" + WEIGHT_RUBRIC + """【全书节点索引】（id | 名称）—— 只给名称，用于把相距较远的章节连起来：
{index}

【本批节点详情】（id | 名称 | 类型 | 简述 | 原文短句）
{batch}

现在输出 edges JSON。"""

#: 连结阶段每批的节点数（详情粒度）与批次上限（控制成本上界）。
LINK_BATCH_NODES = 60
LINK_MAX_BATCHES = 24
#: 单批最多接受的边数，防止模型一次吐出海量边。
LINK_MAX_EDGES_PER_BATCH = 300
#: 连结阶段单批 prompt 允许占用的上下文窗口比例（剩下的留给输出与系统开销）。
#: 超过就退化为邻批索引，再超就不带索引——避免大书直接把上下文撑爆。
LINK_BUDGET_RATIO = 0.5
#: 每节点详情（名称/类型/简述/原文短句）的 token 粗估，用于按预算反推批次大小。
LINK_TOKENS_PER_NODE = 100
#: 建图单次调用的输出预算。太小会让长章节/大批次的 JSON 在中间被截断，报出来却是
#: `Expecting ',' delimiter` —— 看起来像模型输出不合法，实际是预算不足。实测 Waves
#: 整书：3000 预算下 164 章有 30 章、24 个连结批次有 16 个因此被丢弃。
GRAPH_MAX_OUTPUT_TOKENS = 8_000
#: 被截断时用更大预算重试一次（模型 context/max_output 通常远大于此）。
#: 48000 覆盖"一章抽出两三百个知识点"的极端章节：实测 164 章里 ch162 在 32000
#: 才成功（234 个知识点），继续调高的成本只在真正需要时才付出。
GRAPH_MAX_OUTPUT_TOKENS_RETRY = 48_000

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
NODE_TYPES = ("concept", "definition", "example", "theorem", "method", "other")


def graph_content_hash(data: dict) -> str:
    """图内容指纹：只取语义字段，忽略时间戳/origin 等元数据。

    外部程序据此判断"拉回来的图是不是自己刚推上去的"，避免 PUT↔拉取回环。
    节点按 id、边按 (source,target,relation) 排序，保证与顺序无关。
    """
    nodes = sorted(
        ([str(n.get("id", "")), str(n.get("label", "")), str(n.get("type", "")),
          str(n.get("summary", ""))] for n in data.get("nodes") or []),
        key=lambda x: x[0],
    )
    # 排序键必须含 weight：同 (source,target,relation) 的重复边若只按前三项排，
    # Python 稳定排序会保留输入顺序，正反序输入得到不同指纹，防回环判据失效。
    edges = sorted(
        ([str(e.get("source", "")), str(e.get("target", "")), str(e.get("relation", "")),
          float(e.get("weight", 0.0))] for e in data.get("edges") or []),
        key=lambda x: (x[0], x[1], x[2], x[3]),
    )
    blob = json.dumps({"n": nodes, "e": edges}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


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


def _first_chapter(node: dict) -> int:
    """节点最早出现的章号，用于把批次按书序排开。缺失/非法一律当 0（排在最前）。"""
    chapters = []
    for src in node.get("sources") or []:
        try:
            chapters.append(int(src.get("chapter") or 0))
        except (TypeError, ValueError):
            continue
    return min(chapters) if chapters else 0


def _resolve_endpoint(raw, by_id: dict[str, str], by_label: dict[str, str],
                      by_norm: dict[str, set[str]]) -> str | None:
    """把模型给的边端点解析成节点 id。

    顺序：id（大小写不敏感）→ 精确 label（含小写）→ **匹配级归一**。
    最后一级只有在归一结果唯一时才采纳：第一阶段用 ``label.lower()`` 做节点身份，
    所以 ``SVM 算法`` 与 ``SVM算法`` 是两个不同节点，而 ``_norm_for_match`` 会把它们
    归一成同一个键。若此时随便取"先出现者"，就会把边静默连到错误的节点上（实测
    会出现自环被丢、另一个节点一条边都没有）。宁可丢边也不能错连。
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    hit = by_id.get(text) or by_id.get(text.lower())
    if hit:
        return hit
    hit = by_label.get(text) or by_label.get(text.lower())
    if hit:
        return hit
    ids = by_norm.get(_norm_for_match(text)) or set()
    return next(iter(ids)) if len(ids) == 1 else None


def _norm_for_match(s: str) -> str:
    """匹配用归一：去空白与常见标点差异，保留字符顺序。

    模型摘录 quote 时常改动空格/换行/全半角标点，直接 find 会漏命中。
    """
    return "".join(c for c in s.lower() if not c.isspace() and c not in "，。、；：！？,.;:!?\"'“”‘’()（）[]【】")


def locate_chunk(book, chapter_index: int, label: str, quote: str | None) -> str | None:
    """在本章分块中定位知识点真实出处，返回 chunk_id。

    优先级：quote 原文命中 > label 命中 > 章首段兜底。
    quote 取最长可命中前缀（模型可能摘录过长或尾部改写），逐段回退保证鲁棒。
    """
    ch = next((c for c in book.chapters if c.index == chapter_index), None)
    if ch is None or not ch.chunk_ids:
        return None
    chunks = [(cid, book.chunks[cid]) for cid in ch.chunk_ids if cid in book.chunks]
    # 兜底必须是**真实存在**的分块：chunk_ids 可能含已被清理的 id，
    # 直接取 [0] 会返回不存在的 chunk_id，下游 GET chunks 拿 404。
    fallback = chunks[0][0] if chunks else None
    if not chunks:
        return fallback

    q = _norm_for_match(str(quote or ""))
    if q:
        # 从长到短尝试前缀：整句命中最佳，退化到 >=8 字的前缀仍可定位
        for cut in (len(q), max(8, int(len(q) * 0.6)), 8):
            probe = q[:cut]
            if len(probe) < 8:
                continue
            for cid, chunk in chunks:
                if probe in _norm_for_match(chunk.text):
                    return cid
    lbl = _norm_for_match(label)
    if lbl:
        for cid, chunk in chunks:
            if lbl in _norm_for_match(chunk.text):
                return cid
    return fallback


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
        rel = str(e.get("relation", "relates")).strip().lower()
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
    #: 发起时的书 id：换书后据此作废本任务结果，避免旧书图被当成有效成品
    book_id: str | None = None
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
    #: 每会话保留的**终态**任务数上限。running 任务永不裁剪。
    #: 只增不删会让内存与 latest_result 的遍历成本随建图次数线性增长。
    KEEP_FINISHED_PER_SESSION = 5

    def __init__(self, models: ModelRegistry, sessions: SessionManager):
        self.models = models
        self.sessions = sessions
        self.tasks: dict[str, GraphBuildTask] = {}

    def _prune_finished(self, session_id: str) -> None:
        """裁剪本会话过多的终态任务，保留最近若干个供查询。"""
        finished = [t for t in self.tasks.values()
                    if t.session_id == session_id and t.status != "running"]
        if len(finished) <= self.KEEP_FINISHED_PER_SESSION:
            return
        finished.sort(key=lambda t: t.created_at)
        for t in finished[:len(finished) - self.KEEP_FINISHED_PER_SESSION]:
            self.tasks.pop(t.id, None)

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
        self._prune_finished(session_id)
        task = GraphBuildTask(id=f"gb-{uuid.uuid4().hex[:8]}", session_id=session_id,
                              model_id=mid, book_id=book.id)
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
        # 索引/参考文献这类"条目页"不参与建图：它们是「词条, 页码」，模型会把每个
        # 词条都当知识点，输出爆掉（实测 INDEX 章 183 个节点、48000 token 仍截断）。
        # 阅读与目录不受影响，只是不成图。
        active_chapters = []
        skipped: list[int] = []
        for ch in book.chapters:
            text = "\n".join(book.chunks[cid].text for cid in ch.chunk_ids if cid in book.chunks)
            if looks_like_index_section(text):
                skipped.append(ch.index)
            else:
                active_chapters.append(ch)
        if skipped:
            task.progress["chapters_skipped"] = skipped
            task.progress["chapters_total"] = len(active_chapters)
        #: node id -> 该知识点的原文短句（第一阶段模型给的 quote）。模型摘录优先，
        #: 可以被子序列章节的更好摘录覆盖。
        node_quotes: dict[str, str] = {}
        #: node id -> 分块正文里的兜底切片。只在**没有**模型摘录时使用，
        #: 且不覆盖已有值（取第一次定位到的位置）。
        node_quote_fallback: dict[str, str] = {}
        lock = asyncio.Lock()

        def book_changed() -> bool:
            """换书检测：本任务绑定的是旧书时必须停止，否则旧书图会覆盖新书。"""
            try:
                return self.sessions.get(task.session_id).book_id != task.book_id
            except KeyError:
                return True

        async def do_chapter(ch) -> None:
            async with sem:
                if s.deleted or task.status != "running":
                    return
                if book_changed():
                    task.status = "cancelled"
                    task.error = "会话已换书，本次建图作废"
                    return
                text = "\n\n".join(book.chunks[cid].text for cid in ch.chunk_ids if cid in book.chunks)
                if not text.strip():
                    async with lock:
                        task.progress["chapters_done"] += 1
                    return
                prompt = EXTRACT_PROMPT.replace("{chapter}", str(ch.index)).replace("{title}", ch.title).replace("{text}", text[:12000])
                try:
                    # 结构化抽取强制关思考：①思考模式下 temperature 被 API 忽略，
                    # 档位定标的确定性前提失效；②reasoning 会吃光 max_tokens 导致
                    # content 为空。输出预算与截断重试统一由 _ask_json 处理。
                    data = await self._ask_json(task.model_id, prompt, f"第{ch.index}章")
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
                        # 真实出处定位：quote 原文命中 > label 命中 > 章首段兜底。
                        # 旧实现恒写章首段，导致下游拿到误导性原文片段。
                        src = {"chapter": ch.index,
                               "chunk_id": locate_chunk(book, ch.index, label, n.get("quote"))}
                        if norm in all_nodes:
                            node = all_nodes[norm]
                            if src not in node["sources"]:
                                node["sources"].append(src)
                        else:
                            node = {
                                "id": f"n{len(all_nodes) + 1}",
                                "label": label,
                                "type": n.get("type", "concept"),
                                "summary": ("" if n.get("summary") is None else str(n.get("summary")))[:300],
                                "sources": [src],
                            }
                            all_nodes[norm] = node
                        # 原文短句：模型摘录的 quote 最准（后到的可以覆盖先到的）；
                        # 没有 quote 时用"label 命中位置附近"的切片兜底——直接取分块
                        # 开头往往不含知识点本身，连结阶段会看到一段无关正文。
                        quote = str(n.get("quote") or "").strip()
                        if quote:
                            node_quotes[node["id"]] = quote[:60]
                        elif src["chunk_id"] and node["id"] not in node_quote_fallback:
                            chunk_text = book.chunks[src["chunk_id"]].text
                            pos = chunk_text.find(label)
                            if pos >= 0:
                                start = max(0, pos - 10)
                                node_quote_fallback[node["id"]] = chunk_text[start:start + 60].strip()
                            else:
                                node_quote_fallback[node["id"]] = chunk_text.strip()[:60]
                        key_to_id[str(n.get("key", label))] = node["id"]
                        key_to_id[label] = node["id"]
                    for e in edges_raw:
                        if not isinstance(e, dict):
                            continue
                        src = key_to_id.get(str(e.get("source", "")))
                        dst = key_to_id.get(str(e.get("target", "")))
                        if src and dst and src != dst:
                            relation = str(e.get("relation", "relates")).strip().lower()
                            relation = _RELATION_ALIASES.get(relation, relation)
                            if relation not in RELATION_WEIGHTS:
                                relation = "relates"
                            all_edges.append({"source": src, "target": dst,
                                              "relation": relation,
                                              "weight": normalize_weight(relation, e.get("weight")),
                                              "evidence": ("" if e.get("evidence") is None else str(e.get("evidence")))[:300]})
                    task.progress["chapters_done"] += 1
                s.bus.publish("graph_build.progress", {"task_id": task.id, **task.progress})

        try:
            await asyncio.gather(*[do_chapter(ch) for ch in active_chapters])
            # 第二阶段：全书连结。第一阶段按章抽取时，prompt 明确要求 edge 端点是
            # 本章节点，且合并时 key_to_id 每章重置 —— 跨章关系既提不出来也解析不了，
            # 图实际上是各章子图的并集。这里在全书节点表上补一轮跨章边（只加边不加点）。
            if (all_nodes and task.status == "running" and not s.deleted
                    and not book_changed()):
                keys_before = {(e["source"], e["target"], e["relation"]) for e in all_edges}
                await self._link_edges(
                    task, s, list(all_nodes.values()), all_edges,
                    {**node_quote_fallback, **node_quotes},  # 模型摘录优先于分块兜底
                    book_changed, len(book.chapters), keys_before)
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
            # 落盘前再校验一次：gather 期间可能已换书，旧书结果绝不能覆盖新书。
            if book_changed():
                task.status = "cancelled"
                task.error = "会话已换书，本次建图作废"
                task.result = None
                return
            # 全章抽取失败（模型鉴权/额度/JSON 全错）时 nodes 为空：
            # 标 error 而非 done+空图，否则下游把"done 但无节点"当无图反复重建烧额度。
            if not all_nodes:
                task.status = "error"
                task.error = ("所有章节均未抽取出知识点"
                              + (f"；章节错误: {task.progress.get('chapter_errors')}"
                                 if task.progress.get("chapter_errors") else "（章节内容为空或模型输出非法）"))
                task.result = None
                if not s.deleted:
                    s.bus.publish("graph_build.finished", {"task_id": task.id, "error": task.error})
                return
            task.result = {
                "status": "done",
                "book": {"title": book.title, "session_id": task.session_id,
                         "book_id": task.book_id},
                "nodes": list(all_nodes.values()),
                "edges": edges,
            }
            task.status = "done"
            if not s.deleted:
                await self.sessions.store.save(f"graph-{task.session_id}", task.result)
                s.bus.publish("graph_build.finished", {"task_id": task.id,
                                                       "nodes": len(all_nodes), "edges": len(edges),
                                                       # 第二阶段新增的跨章边数（可选字段，前端可忽略）
                                                       "linked_edges": task.progress.get("link_edges", 0)})
        except asyncio.CancelledError:
            task.status = "cancelled"
            # 补默认原因：路由取消/换书取消走这里，若不写 error，
            # 等待方只能报"建图cancelled: 未给出原因"，可观测性丢失。
            if not task.error:
                task.error = "建图被取消（会话换书、删除或用户主动取消）"
            raise
        except Exception as e:
            task.status = "error"
            task.error = str(e)
            if not s.deleted:
                s.bus.publish("graph_build.finished", {"task_id": task.id, "error": str(e)})
        finally:
            # 只在 start() 前裁剪不够：新任务在之后才结束，顺序建图会累积到
            # KEEP+1，并发时可达 KEEP+N。终态后也裁一次，上界才真正成立。
            if task.status != "running":
                self._prune_finished(task.session_id)

    async def _ask_json(self, model_id: str, prompt: str, what: str) -> dict:
        """调用模型并把 content 解析成 JSON；输出被截断时自动加大预算重试一次。

        截断的典型症状是 json 解析报 `Expecting ',' delimiter`（在 ~8–11k 字符处），
        很容易被当成"模型输出不合法"而白白丢章。这里显式检查 finish_reason：
        先按 ``GRAPH_MAX_OUTPUT_TOKENS`` 跑，截断就用 ``GRAPH_MAX_OUTPUT_TOKENS_RETRY``
        重试一次，仍截断则抛出带原因的错误（而不是笼统的 JSON 解析失败）。
        """
        truncated = ""
        for budget in (GRAPH_MAX_OUTPUT_TOKENS, GRAPH_MAX_OUTPUT_TOKENS_RETRY):
            resp = await self.models.chat(
                model_id, [{"role": "user", "content": prompt}],
                max_tokens=budget, temperature=0.1, thinking=False)
            content = (resp.get("content") or "").strip()
            if resp.get("finish_reason") == "length":
                truncated = (f"{what}输出达到 max_tokens={budget} 上限被截断（JSON 不完整）；"
                             "可减少章节内容/批次节点数，或调大模型输出预算")
                continue
            if not content:
                raise ValueError(f"{what}模型返回空 content")
            data = _parse_json(content)
            if not isinstance(data, dict):
                raise ValueError(f"{what}抽取结果不是 JSON 对象")
            return data
        raise ValueError(truncated)

    async def _link_one(self, model_id: str, batch: list[dict], index_text: str,
                        quotes: dict[str, str], depth: int = 0) -> list:
        """处理一个连结批次；输出装不下时把批次对半拆开再试（最多两 layers）。

        节点极密的书会出现"一批 124 个节点、模型想连出几百条边"的情况，输出预算
        再加也会截断。此时把批次减半是最直接的降载方式——每半仍带全书索引，
        所以跨章关系不会因此丢失，只是被拆到不同批次里。
        """
        detail = "\n".join(
            f"{n['id']} | {n['label']} | {n['type']} | "
            f"{str(n.get('summary') or '')[:60]} | {quotes.get(n['id'], '')[:60]}"
            for n in batch)
        prompt = LINK_PROMPT.replace("{index}", index_text).replace("{batch}", detail)
        try:
            data = await self._ask_json(model_id, prompt, f"连结批次({len(batch)}节点)")
            raw = data.get("edges")
            if not isinstance(raw, list):
                raise ValueError("连结结果缺少 edges 数组")
            return raw
        except ValueError as e:
            # 只对"截断"做拆分；真正的 JSON 语法错误拆小也没用
            if depth >= 2 or len(batch) < 8 or "截断" not in str(e):
                raise
            mid = len(batch) // 2
            out: list = []
            for half in (batch[:mid], batch[mid:]):
                out.extend(await self._link_one(
                    model_id, half, index_text, quotes, depth + 1))
            return out

    async def _link_edges(self, task, s, nodes: list[dict], edges: list[dict],
                          quotes: dict[str, str], book_changed, chapter_count: int,
                          keys_before: set[tuple]) -> None:
        """第二阶段：在全书节点表上补跨章关系边（原地追加到 edges）。

        只加边、不加点 —— 节点集合由第一阶段决定，这里只负责把它们连起来。
        按"最早出现的章"排序分批：每批给节点详情（简述 + 原文短句），并附一份
        **全书 id+名称索引**，让模型能把相距很远的章节连起来。

        成本与上下文：索引随节点数线性增长，所以按模型 context_window 做预算——
        全书索引放不下就退化为"邻批索引"（本批章号 ± 一批跨度），再放不下就不带
        索引。实际用的是哪一种记在 ``progress.link_index`` 里（full/window/none）。
        单批失败只记进 ``progress.link_errors``，不影响第一阶段已得结果。
        """
        if chapter_count < 2 or len(nodes) < 2:
            return
        ordered = sorted(nodes, key=lambda n: (_first_chapter(n), n["id"]))
        by_id: dict[str, str] = {}
        by_label: dict[str, str] = {}
        by_norm: dict[str, set[str]] = {}
        for n in ordered:
            by_id[n["id"]] = n["id"]
            by_id.setdefault(n["id"].lower(), n["id"])
            label = n["label"].strip()
            by_label.setdefault(label, n["id"])
            by_label.setdefault(label.lower(), n["id"])
            by_norm.setdefault(_norm_for_match(label), set()).add(n["id"])
        chapter_of = {n["id"]: _first_chapter(n) for n in ordered}

        try:
            window = int(self.models.get(task.model_id).context_window)
        except Exception:
            window = 128_000
        budget = max(4_000, int(window * LINK_BUDGET_RATIO))
        # 批次大小同时受两个约束：批数上限（成本）与单批预算（上下文）。
        # 只缩索引不缩批次是不够的——detail 本身也会撑爆小窗口。
        detail_budget = max(1_000, budget - 1_500)  # 留给定标表与输出
        size = max(LINK_BATCH_NODES, math.ceil(len(ordered) / LINK_MAX_BATCHES))
        size = min(size, max(4, detail_budget // LINK_TOKENS_PER_NODE))
        batches = [ordered[i:i + size] for i in range(0, len(ordered), size)]
        task.progress["link_batches_total"] = len(batches)
        task.progress["link_batches_done"] = 0
        index_full = "\n".join(f"{n['id']} | {n['label']}" for n in ordered)

        proposed = 0
        dropped = 0
        link_keys: set[tuple] = set()
        index_modes: set[str] = set()
        for no, batch in enumerate(batches, start=1):
            if task.status != "running" or book_changed():
                return
            detail = "\n".join(
                f"{n['id']} | {n['label']} | {n['type']} | "
                f"{str(n.get('summary') or '')[:60]} | {quotes.get(n['id'], '')[:60]}"
                for n in batch)
            lo = min(chapter_of[n["id"]] for n in batch)
            hi = max(chapter_of[n["id"]] for n in batch)
            span = max(1, hi - lo)
            index_window = "\n".join(
                f"{n['id']} | {n['label']}" for n in ordered
                if lo - span <= chapter_of[n["id"]] <= hi + span)
            detail_tokens = estimate_tokens(detail)
            if detail_tokens + estimate_tokens(index_full) <= budget:
                index_text, mode = index_full, "full"
            elif detail_tokens + estimate_tokens(index_window) <= budget:
                index_text, mode = index_window, "window"
            else:
                index_text, mode = "", "none"
            index_modes.add(mode)
            added = 0
            try:
                raw_edges = await self._link_one(task.model_id, batch, index_text, quotes)
                for idx, e in enumerate(raw_edges):
                    if added >= LINK_MAX_EDGES_PER_BATCH:
                        # 超出单批上限的剩余边全部计入丢弃，避免"看起来提了很多却没落地"
                        dropped += max(0, len(raw_edges) - idx)
                        break
                    if not isinstance(e, dict):
                        dropped += 1
                        continue
                    src = _resolve_endpoint(e.get("source"), by_id, by_label, by_norm)
                    dst = _resolve_endpoint(e.get("target"), by_id, by_label, by_norm)
                    if not src or not dst or src == dst:
                        dropped += 1
                        continue
                    relation = str(e.get("relation", "relates")).strip().lower()
                    relation = _RELATION_ALIASES.get(relation, relation)
                    if relation not in RELATION_WEIGHTS:
                        relation = "relates"
                    edges.append({
                        "source": src, "target": dst, "relation": relation,
                        "weight": normalize_weight(relation, e.get("weight")),
                        "evidence": ("" if e.get("evidence") is None else str(e.get("evidence")))[:300],
                    })
                    link_keys.add((src, dst, relation))
                    added += 1
            except asyncio.CancelledError:
                raise
            except Exception as e:
                task.progress.setdefault("link_errors", []).append(
                    {"batch": no, "error": str(e)[:200]})
            proposed += added
            task.progress["link_batches_done"] = no
            task.progress["link_proposed"] = proposed
            task.progress["link_dropped"] = dropped
            task.progress["link_index"] = "+".join(sorted(index_modes))
            # 每批都刷新净新增：中途被取消/换书提前 return 时，进度里也得有真实值，
            # 否则 finished 只能用 .get(..., 0) 兜成 0（会误报"一条都没连上"）。
            task.progress["link_edges"] = len(link_keys - keys_before)
            if not s.deleted:
                s.bus.publish("graph_build.progress", {"task_id": task.id, **task.progress})

    def cancel(self, task_id: str, reason: str = "") -> bool:
        t = self.tasks.get(task_id)
        if t is None or t.status != "running" or t._task is None:
            return False
        if reason:
            t.error = reason
        t._task.cancel()
        return True

    async def latest_result(self, session_id: str) -> dict | None:
        # 换书后 attach_book 已删落盘图；内存里的旧任务结果也必须一并作废，
        # 否则旧书成品仍会被返回（下游误判"已有图"而复用旧书知识点）。
        try:
            s = self.sessions.get(session_id)
            current_book = s.book_id
        except KeyError:
            current_book = None
        # 只丢弃**已结束**的旧书结果；running 任务必须保留，
        # 否则 GET /api/graph-build/{id} 404、无法取消，且它仍会跑完覆盖落盘。
        # running 的作废由 _execute 的 book_changed 检查负责。
        stale = [tid for tid, t in self.tasks.items()
                 if t.session_id == session_id and t.status != "running"
                 and getattr(t, "book_id", None) is not None
                 and t.book_id != current_book]
        for tid in stale:
            self.tasks.pop(tid, None)

        # 外部图程序回写的成品（origin=external）优先：它经过算法处理，视为权威版本。
        stored = await self.sessions.store.load(f"graph-{session_id}")
        # 落盘图若带 book_id 且与当前书不符，一律作废（换书竞态的最后一道防线）
        if isinstance(stored, dict):
            sbid = (stored.get("book") or {}).get("book_id") if isinstance(stored.get("book"), dict) else None
            if sbid is not None and current_book is not None and sbid != current_book:
                stored = None
        if isinstance(stored, dict) and stored.get("origin") == "external":
            return _migrate_legacy_graph(stored)
        # 只看本会话任务，避免遍历全部会话的历史任务（成本随建图次数线性增长）
        mine = [t for t in self.tasks.values() if t.session_id == session_id]
        for t in sorted(mine, key=lambda x: x.created_at, reverse=True):
            if t.status == "done" and t.result:
                return t.result
        if stored is None:
            return None
        # 旧版本落盘（contrasts / weight 恒 1.0）读取时迁移，保证对外契约一致
        return _migrate_legacy_graph(stored)

    async def put_external(self, session_id: str, payload: dict) -> dict:
        """接收外部图程序回写的成品图：校验结构 → 档位归一 → 去重 → 覆盖落盘。

        与自建路径共用同一套定标/去重规则，保证两条来源的产物语义一致。
        标记 origin=external 供 latest_result 优先返回；content_hash 供外部程序防回环。
        """
        if not isinstance(payload, dict):
            raise ValueError("请求体必须是 JSON 对象")
        nodes_raw = payload.get("nodes")
        edges_raw = payload.get("edges", [])
        if not isinstance(nodes_raw, list) or not nodes_raw:
            raise ValueError("nodes 必须是非空数组")
        if not isinstance(edges_raw, list):
            raise ValueError("edges 必须是数组")

        nodes: list[dict] = []
        ids: set[str] = set()
        labels: set[str] = set()
        for n in nodes_raw:
            if not isinstance(n, dict):
                raise ValueError("node 必须是对象")
            # null 不能当字符串接受：str(None) == "None" 会让缺字段的节点混进图，
            # 且多个 null 节点都变 "None" 后报"id 重复"，错误信息误导。
            # 与外部图程序的 validate_graph 同规则，保证往返一致。
            raw_id, raw_label = n.get("id"), n.get("label")
            if raw_id is None or raw_label is None:
                raise ValueError("node 的 id 与 label 不得为 null")
            if isinstance(raw_id, bool) or isinstance(raw_label, bool):
                raise ValueError("node 的 id 与 label 不得为布尔值")
            nid = str(raw_id).strip()
            label = str(raw_label).strip()
            if not nid or not label:
                raise ValueError("node 需要非空 id 与 label")
            if nid in ids:
                raise ValueError(f"节点 id 重复: {nid}")
            # label 规范化后唯一：跨章合并本就以 strip().lower() 为身份，
            # 外部回写若带同义 label 会让下游图程序拒收（往返断裂）。
            nl = label.lower()
            if nl in labels:
                raise ValueError(f"节点 label 规范化后重复: {label}")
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
                if isinstance(ch, bool) or not isinstance(ch, int):
                    ch = None
                # 与 kgraph validate_graph 同规则：chunk_id 非 str 置 null；
                # page 只接受有限数值（bool/NaN/inf/字符串置 null）——否则 NaN 落盘后
                # GET /graph 的 JSON 序列化永久 500，毒化整个会话的图入口。
                cid = src.get("chunk_id")
                if not isinstance(cid, str):
                    cid = None
                item = {"chapter": ch, "chunk_id": cid}
                page = src.get("page")
                if isinstance(page, (int, float)) and not isinstance(page, bool) and math.isfinite(page):
                    item["page"] = page
                if item not in sources:
                    sources.append(item)
            nodes.append({"id": nid, "label": label, "type": ntype,
                          "summary": ("" if n.get("summary") is None else str(n.get("summary")))[:300], "sources": sources})

        best: dict[tuple, dict] = {}
        for e in edges_raw:
            if not isinstance(e, dict):
                raise ValueError("edge 必须是对象")
            src, dst = str(e.get("source", "")), str(e.get("target", ""))
            if src not in ids or dst not in ids:
                raise ValueError(f"边引用了不存在的节点: {src} -> {dst}")
            if src == dst:
                continue
            rel = str(e.get("relation", "relates")).strip().lower()
            rel = _RELATION_ALIASES.get(rel, rel)
            if rel not in RELATION_WEIGHTS:
                rel = "relates"
            item = {"source": src, "target": dst, "relation": rel,
                    "weight": normalize_weight(rel, e.get("weight")),
                    "evidence": ("" if e.get("evidence") is None else str(e.get("evidence")))[:300]}
            k = (src, dst, rel)
            cur = best.get(k)
            if cur is None or item["weight"] > cur["weight"]:
                if cur is not None and not item["evidence"] and cur.get("evidence"):
                    item["evidence"] = cur["evidence"]
                best[k] = item
            elif not cur.get("evidence") and item["evidence"]:
                best[k] = {**cur, "evidence": item["evidence"]}

        book = self.sessions.get_book(session_id)
        s = self.sessions.get(session_id)
        payload_book = payload.get("book")
        if not isinstance(payload_book, dict):
            payload_book = {}
        # 延迟回写防护：外部程序可能在换书**之后**才把旧书成品 PUT 上来。
        # 只按当前 s.book_id 打标会把旧书图伪装成新书成品，绕过换书作废的三重防护。
        # payload 显式带 book_id 时必须与当前书一致，否则拒收。
        claimed = payload_book.get("book_id")
        if claimed is not None and claimed != s.book_id:
            raise ValueError(
                f"图声明属于 book_id={claimed}，会话当前书为 {s.book_id}；"
                "请对当前书重新建图后再回写")
        result = {
            "status": "done",
            "origin": "external",
            # 标题以**当前书**为准，不用 payload 里可能过期的 title
            "book": {"title": (book.title if book else "") or payload_book.get("title") or "",
                     "session_id": session_id,
                     # 绑定当前书：换书后 latest_result 据此作废，防旧书图复活
                     "book_id": s.book_id},
            "nodes": nodes,
            "edges": list(best.values()),
            "updated_at": time.time(),
        }
        result["content_hash"] = graph_content_hash(result)
        # 会话已删除时不落盘、不发事件（与 _execute 的 deleted 保护一致），
        # 否则被删会话的图文件会"复活"。
        if not s.deleted:
            await self.sessions.store.save(f"graph-{session_id}", result)
            s.bus.publish("graph.updated", {"session_id": session_id, "origin": "external",
                                            "nodes": len(nodes), "edges": len(result["edges"])})
        return result