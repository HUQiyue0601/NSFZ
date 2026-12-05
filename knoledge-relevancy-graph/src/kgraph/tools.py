"""agent 工具定义：帮助 / 罗列筛选 / 节点标注 / 算法检索。

工具描述里明确区分相似功能差异（需求硬要求），避免 agent 混用。
经 WS /ws/frontend 注册到 harness，实际调用名带 frontend_ 前缀。
"""
from __future__ import annotations

from .contract import MASTERY_LEVELS, VALUE_LEVELS
from .retrieval import MODES, MODE_WEIGHTS
from .annotations import quality_table

HELP_OVERVIEW = """知识连通图服务：一本书=一个会话(session_id)。四类工具，按用途选择：

【1. 入库】kg_import —— 首次使用某会话必须先调。幂等：已有图直接复用，不会重复烧钱建图。
【2. 罗列筛选】kg_list_chapters / kg_list_nodes —— 平铺清单，不做图遍历。
【3. 节点】kg_get_node / kg_annotate —— 单点详情与用户状态标注。
【4. 检索】kg_retrieve —— 核心算法：从某点出发算语义距离，产出有序教学链+每环建议。

■ 易混淆功能辨析（重要）
· kg_list_nodes vs kg_retrieve：前者是**过滤清单**（按章节/掌握度/复习价值/生僻度筛，无序或按字段排序）；
  后者是**图算法延伸**（从一个知识点出发，综合边权/节点状态/语义距离选出相关点并排成可学顺序）。
  要"列出第3章所有没掌握的点"→ list_nodes；要"从导数出发该学什么、按什么顺序讲"→ retrieve。
· kg_list_chapters vs kg_list_nodes(chapter=N)：前者只给章节概览与节点数；后者给该章知识点明细。
· kg_get_node vs kg_retrieve：前者看**单点**的邻居/先修/后继全貌（静态结构）；后者给**多点教学路径**（动态排序）。
· kg_annotate 的 mastery vs quality：mastery 是**当前掌握水平**（静态档位）；
  quality 是**本次作答质量**（触发 SM-2 递推、安排下次复习时间）。只更新水平传 mastery；
  刚出过题拿到作答结果传 quality（可同时传 mastery）。

■ 四种检索 mode 的区别
· learn  新学一片区：优先"就绪且未掌握"的点，强制补齐未掌握硬先修。不含出发点本身。
· review 到期复习：优先逾期紧迫度高的点，**不做先修闭包、不补新知识点**。
· answer 定点答疑：视野窄、聚焦出发点邻域，**无条件含出发点本身**；其位置由硬先修约束决定（先修入选时排在它前面），不保证是第一环。
· survey 全景梳理：视野宽、偏重桥接重要性，软先修也可纳入。不含出发点。

■ 教学链读法
chain 数组已按可学顺序排好，逐环讲解即可。每环含：
  advice[]          教学建议（先修提醒/温启动/易混淆预警/合并介绍/整体先行/实例锚定/检索练习/可跳过/跨章呼应）
  alternate_routes  同一目标的其他讲法（如"先修链讲法"vs"类比+应用讲法"），可按用户背景切换
  future_entry      本点先修尚未掌握时，提示将来应从哪个更早的端点开始学
  readiness         就绪度=先修掌握度的木桶值(0.7·min+0.3·mean)；越低说明先修越不足。
                    是否有缺口以 future_entry/advice 为准，不要单看某个阈值。
deferred 列出因分数阈值/链长上限/闭包上限被推迟的点（三桶互不重叠、都不含已入链节点），可后续追加检索。
order_notes 会提示：先修环、截断平移/留空、全部候选低分时的降级返回、以及"链首仍有链外未掌握硬先修"
——后者附建议起点，此时别直接照链开讲，先补基础或从该起点另起检索。
filters 只约束候选与 alternate_routes；**先修闭包可越过 filters**（可学性优先），越界点 reason=prerequisite_gap。
"""


def _levels_desc(levels) -> str:
    return "/".join(str(x) for x in levels)


def tool_specs(prefix: str = "kg") -> list[dict]:
    p = prefix
    return [
        {
            "name": f"{p}_help",
            "description": "获取本服务完整使用说明与易混淆功能辨析。不确定该用哪个工具时先调这个。topic 可选：overview(默认)/modes/advice/quality/params。",
            "parameters": {"type": "object", "properties": {
                "topic": {"type": "string", "enum": ["overview", "modes", "advice", "quality", "params"],
                          "description": "帮助主题，默认 overview"},
            }},
        },
        {
            "name": f"{p}_import",
            "description": "把某会话的知识连通图入库（首次使用必调）。幂等：harness 已有成品图则直接复用，不重复触发 LLM 建图。返回节点/边/章节数与标注保留情况。",
            "parameters": {"type": "object", "properties": {
                "session_id": {"type": "string"},
                "force_build": {"type": "boolean", "description": "true 才强制重新建图（会消耗模型额度），默认 false"},
                "push_back": {"type": "boolean", "description": "处理后是否回写 harness（默认 true）"},
                "wait": {"type": "boolean", "description": "建图中是否等待完成，默认 true"},
            }, "required": ["session_id"]},
        },
        {
            "name": f"{p}_list_chapters",
            "description": "列出会话书籍的章节概览（章节号/知识点数/节点id）。只要章节骨架时用这个；要某章知识点明细用 list_nodes(chapter=N)。",
            "parameters": {"type": "object", "properties": {
                "session_id": {"type": "string"},
            }, "required": ["session_id"]},
        },
        {
            "name": f"{p}_list_nodes",
            "description": ("分层筛选知识点清单（平铺过滤，不做图遍历）。支持章节/类型/掌握度区间/复习价值/生僻度/仅未标注/仅到期。"
                            "要『从某点出发按教学顺序延伸』请改用 retrieve。"),
            "parameters": {"type": "object", "properties": {
                "session_id": {"type": "string"},
                "chapter": {"type": "integer", "description": "限定章节号"},
                "node_types": {"type": "array", "items": {"type": "string",
                               "enum": ["concept", "definition", "example", "theorem", "method", "other"]}},
                "mastery_min": {"type": "number", "description": f"掌握度下限，档位 {_levels_desc(MASTERY_LEVELS)}；未标注按 0.5 计"},
                "mastery_max": {"type": "number", "description": "掌握度上限"},
                "unannotated_only": {"type": "boolean", "description": "只看从未标注过掌握度的点"},
                "review_value_min": {"type": "number", "description": f"复习价值下限，档位 {_levels_desc(VALUE_LEVELS)}"},
                "rarity_min": {"type": "number", "description": "生僻程度下限"},
                "due_only": {"type": "boolean", "description": "只看已到复习期的点"},
                "sort_by": {"type": "string", "enum": ["chapter", "mastery", "urgency", "review_value", "rarity", "label"]},
                "limit": {"type": "integer", "description": "默认100"},
                "offset": {"type": "integer"},
            }, "required": ["session_id"]},
        },
        {
            "name": f"{p}_get_node",
            "description": "查单个知识点详情：摘要/溯源/标注/全部邻居边/先修/后继/枢纽罚。看单点静态结构用它；要多点教学路径用 retrieve。node 可传 id 或 label。",
            "parameters": {"type": "object", "properties": {
                "session_id": {"type": "string"},
                "node": {"type": "string", "description": "节点 id 或 label"},
                "with_neighbors": {"type": "boolean", "description": "默认 true"},
            }, "required": ["session_id", "node"]},
        },
        {
            "name": f"{p}_annotate",
            "description": ("标注用户对该知识点的状态。mastery=当前掌握水平（静态档位）；"
                            "quality=本次作答质量（0-5，触发SM-2递推并安排下次复习）。两者语义不同，可只传其一。"
                            "支持批量：传 items 数组。"),
            "parameters": {"type": "object", "properties": {
                "session_id": {"type": "string"},
                "node": {"type": "string", "description": "节点 id 或 label（单点标注时必填）"},
                "mastery": {"type": "number", "description": f"掌握程度档位 {_levels_desc(MASTERY_LEVELS)}；不传保持原值"},
                "review_value": {"type": "number", "description": f"复习价值档位 {_levels_desc(VALUE_LEVELS)}"},
                "rarity": {"type": "number", "description": f"生僻程度档位 {_levels_desc(VALUE_LEVELS)}"},
                "review_count": {"type": "integer", "description": "直接设置已复习次数"},
                "increment_review": {"type": "boolean", "description": "已复习次数+1"},
                "quality": {"type": "integer", "description": "本次作答质量0-5：5完全正确/4正确但费力/3大部分正确少量错误/2思路对过程错/1错但能理解答案/0完全空白"},
                "note": {"type": "string", "description": "备注，如用户的具体误解"},
                "items": {"type": "array", "description": "批量标注，每项含 node/label 及上述字段",
                          "items": {"type": "object"}},
            }, "required": ["session_id"]},
        },
        {
            "name": f"{p}_retrieve",
            "description": ("核心算法检索：从某知识点出发，综合边权/关系类型/节点状态/语义距离（非步数）延伸选点，"
                            "补齐未掌握先修，产出**有序教学链**及每环教学建议与备选讲法。"
                            "mode: learn新学/review复习/answer答疑(含出发点)/survey全景。"
                            "只要平铺清单请用 list_nodes。"),
            "parameters": {"type": "object", "properties": {
                "session_id": {"type": "string"},
                "origin": {"type": "string", "description": "出发点节点 id 或 label"},
                "mode": {"type": "string", "enum": list(MODES), "description": "默认 learn"},
                "top_k": {"type": "integer", "description": "候选数上限，默认8；最终链长另受 max_chain 限制"},
                "filters": {"type": "object", "description": "可选 node_types/chapters 过滤"},
            }, "required": ["session_id", "origin"]},
        },
    ]


ADVICE_HELP = [
    {"type": "prerequisite_reminder", "meaning": "本环依赖某未掌握先修，建议先回顾再讲本点"},
    {"type": "warm_start", "meaning": "有已掌握先修且无未掌握硬先修，可从熟悉概念切入建立联系"},
    {"type": "confusion_alert", "meaning": "与某点对比价值高、极易混淆，讲完立即辨析"},
    {"type": "merge_group", "meaning": "存在高相似点，可合并介绍 A、B、C 节省时间"},
    {"type": "whole_first", "meaning": "本点是某整体的组成部分，先给框架再拆解"},
    {"type": "instance_anchor", "meaning": "存在应用边，用具体用例落地抽象概念"},
    {"type": "retrieval_practice", "meaning": "掌握中等(0.25-0.75)且已到期→出题优于重讲；review 模式下未安排过复习→出题摸底"},
    {"type": "skippable", "meaning": "已掌握且无下游依赖，一句带过即可"},
    {"type": "cross_chapter", "meaning": "跨多章反复出现的全书枢纽，指出前后呼应"},
]


def help_payload(topic: str = "overview", params: dict | None = None) -> dict:
    if topic == "modes":
        return {"modes": [
            {"mode": m, "weights": MODE_WEIGHTS[m],
             "includes_origin": m == "answer",
             "closure": {"learn": "硬先修强制", "review": "不做闭包、不补新点",
                         "answer": "仅必要先修", "survey": "软先修可选"}[m]}
            for m in MODES]}
    if topic == "advice":
        return {"advice_types": ADVICE_HELP}
    if topic == "quality":
        return {"quality_scale": quality_table(),
                "rule": "q>=3 递推 ease 与间隔；q<3 重置间隔。ease 域 [1.3, 3.5]，间隔上限 365 天。",
                "note": "quality 是本次作答质量，mastery 是当前掌握水平，二者不同。"}
    if topic == "params":
        return {"algorithm_params": params or {},
                "note": "参数含义见 docs/设计方案.md §5；一般无需调整。"}
    return {"overview": HELP_OVERVIEW, "topics": ["overview", "modes", "advice", "quality", "params"]}