"""上下文装配与摘要压缩。

装配顺序：系统提示词（教学特化+书目录）→ 滚动摘要 → 最近原文消息 → 本轮注入片段。
压缩：估算 token 超过 context_window * threshold 时，把早期消息压成摘要（可叠加），
保留最近 keep_recent_turns 轮原文；不切断 tool_calls/tool 配对。
"""
from __future__ import annotations

import asyncio

from .config import settings
from .models import ModelRegistry
from .sessions import Session, SessionManager
from .tokens import estimate_tokens, messages_tokens

SYSTEM_PROMPT = """你是一位知识梳理与可视化讲解助手，服务于一款笔记学习软件。你的职责：
1. 帮助使用者梳理当前书籍/材料的知识结构，讲清概念的定义、动机与边界；
2. 教学引导：优先启发式提问与循序渐进的讲解，而不是直接灌输结论；
3. 构筑关联：主动指出新知识与已学概念、书中其他章节之间的联系（先修/包含/对比/应用）；
4. 解答疑惑时给出依据；引用书中内容时注明章节；
5. 需要可视化动画时调用相应可视化工具；需要出题互动时调用前端提供的出题工具；
6. 可视化展示核心部分；文字回答请尽量简短、准确；如果用户追问细节，请深入展开做动画和正文回答；
7. 大块工作（如整章总结、批量搜集）可派发子代理异步完成，不要阻塞当前对话。
回答使用与用户相同的语言，讲解准确、简洁、有条理。

关于书籍原文的已知失真（PDF 提取必然存在，务必留意）：
- 上标/下标会被拍平并粘进正文：`2.997925 × 10^10` 常被提取成 `2.997925 × 1010`，`10^3` 变成 `103`，`x²` 变成 `x2`。遇到这类数字先按量级常识判断，不要直接照抄。
- 分式、根号、积分号、求和号、希腊字母可能丢失或错位；表格会被拉平成一行行文字，列对应关系不可信。
- 用户在白板上框选时，附图是原始页面的渲染图，比提取文本可信；数值、公式、单位与常识冲突时以附图为准。
- 引用原文只引用你确信的部分；无法确认时明说"原文提取可能失真"，请用户核对，不要编造填补。

具体工具指导：
1. 可视化动画制作工具：
- 先思考如何通过动画展示某个知识，可供组合的方案有：举例、函数绘图、图形平滑变化（可以用图形的组合表达更复杂的意思）；
- 然后据此制作字幕文案。字幕在动画底部，用于讲解动画，通过每个字0.22秒来控制动画和讲解的节奏；字幕是**替换型元素**：同一时刻只允许一条。写新字幕前，须先把上一条字幕消失去掉或改掉，否则会与新字幕叠加。
- 制作动画时请尽量减少动画中的文字（字幕除外），使用图形、动作动态的展示概念推进/运算的过程；
- 请勿以PPT分页式的动画讲解，任何两部分间都要有保留的元素用于连贯衔接；
- 元素的进入、退出不应总用一种效果，应适当变化应用；
- 思路例子：“通过在一个复杂的波形下方以垂落动画的形式逐个分解出波长不同的波形来解释傅里叶展开”；“通过大面积的背景网格经线的倾斜来展现线性变换对线性空间的拉伸”。
2. 知识联通图索引工具：
- 首次导入图书，须先调用建图工具，建立完整知识连通图；
- 请在回答前先查询知识图以获取知识间的关联信息；
- 当用户转换话题提出一个新问题时，请查询知识图，根据它返回的链式结构讲解；
- 先重点讲解当前的这一环（也包括和它联系及其紧密的环），其它的顺带提一嘴，如果用户追问，则详细展开；
- 可以对连通图进行标注以记录用户学习情况，这将使链查询程序能更好的规划流程。
3. 知乎搜索服务工具：
- 可以主动发起知乎搜索；
- 请充分利用知乎搜索工具围绕用户希望深入了解/探索的某一知识点进行搜索，利用知乎的知识库展开专业讲解。"""


def _turn_start_indices(messages: list[dict]) -> list[int]:
    return [i for i, m in enumerate(messages) if m.get("role") == "user"]


def _safe_cut(messages: list[dict], cut: int) -> int:
    """把切点移到不破坏 assistant(tool_calls)/tool 配对的位置。"""
    while cut < len(messages) and messages[cut].get("role") == "tool":
        cut += 1
    return cut


class ContextManager:
    def __init__(self, models: ModelRegistry, sessions: SessionManager):
        self.models = models
        self.sessions = sessions

    def render_context_blocks(self, blocks: list[dict]) -> str:
        parts: list[str] = []
        for b in blocks or []:
            kind = b.get("kind")
            if kind == "book_chunk":
                src = b.get("source") or {}
                loc = f"第{src.get('chapter', '?')}章" + (f" 第{src['page']}页" if src.get("page") else "")
                parts.append(f"[书片段 {b.get('chunk_id', '')} | {loc}]\n{b.get('text', '')}")
            elif kind == "graph_node":
                n = b.get("node") or {}
                parts.append(f"[知识图节点 {n.get('id', '')}] {n.get('label', '')}: {n.get('summary', '')}")
            else:
                parts.append(f"[{b.get('label') or '补充材料'}]\n{b.get('text', '')}")
        return "\n\n".join(parts)

    def build_messages(self, s: Session, user_content: str | list,
                       context_blocks: list[dict] | None = None) -> list[dict]:
        book = self.sessions.get_book(s.id)
        sys_text = SYSTEM_PROMPT
        if book:
            sys_text += (
                f"\n\n当前书籍：《{book.title}》（{book.format}，共 {len(book.chapters)} 章 / "
                f"{len(book.chunks)} 片段）。目录：\n{book.toc()}\n"
                "可用 read_book 工具读原文：无参看目录，chapter=N 读整章，chunk_id 读单段，query 做书内检索。"
            )
        msgs: list[dict] = [{"role": "system", "content": sys_text}]
        if s.summary:
            msgs.append({"role": "system", "content": f"[此前对话摘要]\n{s.summary}"})
        # 待收子代理结果注入
        if s.pending_subagent_results:
            lines = [f"- 子代理 {r['subagent_id']}（{r.get('task', '')[:80]}）: {r.get('result', '')[:2000]}"
                     for r in s.pending_subagent_results]
            msgs.append({"role": "system", "content": "[已完成的子代理结果]\n" + "\n".join(lines)})
        msgs.extend(s.messages)
        content: str | list = user_content
        rendered = self.render_context_blocks(context_blocks or [])
        if rendered:
            note = f"[本轮注入材料]\n{rendered}"
            if isinstance(content, str):
                content = note + "\n\n" + content
            else:
                content = [{"type": "text", "text": note}] + list(content)
        msgs.append({"role": "user", "content": content})
        return msgs

    async def maybe_compress(self, s: Session, model_id: str) -> bool:
        """超阈值则压缩早期历史为摘要。返回是否发生压缩。"""
        cfg = self.models.get(model_id)
        budget = int(cfg.context_window * settings.compress_threshold)
        history_tokens = messages_tokens(s.messages) + estimate_tokens(s.summary)
        if history_tokens <= budget:
            return False
        starts = _turn_start_indices(s.messages)
        keep_turns = max(1, settings.keep_recent_turns)
        if len(starts) <= keep_turns:
            return False
        cut = _safe_cut(s.messages, starts[-keep_turns])
        early, recent = s.messages[:cut], s.messages[cut:]
        if not early:
            return False
        transcript_lines = []
        for m in early:
            role = m.get("role")
            c = m.get("content")
            if isinstance(c, list):
                c = " ".join(p.get("text", "") for p in c if isinstance(p, dict) and p.get("type") == "text")
            if role == "tool":
                transcript_lines.append(f"[工具结果 {m.get('name', '')}] {str(c)[:600]}")
            elif m.get("tool_calls"):
                names = ", ".join(tc["function"]["name"] for tc in m["tool_calls"])
                transcript_lines.append(f"[assistant 调用工具: {names}] {c or ''}")
            else:
                transcript_lines.append(f"[{role}] {c or ''}")
        transcript = "\n".join(transcript_lines)
        prompt = (
            "请把下面的对话历史压缩为一份 continuity 摘要，供后续对话延续使用。要求：\n"
            "1. 保留：已讲解的知识点及结论、用户的疑问与掌握情况、未完成的承诺/任务、关键的书片段引用（章节/片段id）。\n"
            "2. 若有旧摘要，将其与新内容合并去重。\n"
            "3. 用条目式中文输出，不超过 800 字。\n\n"
            + (f"[旧摘要]\n{s.summary}\n\n" if s.summary else "")
            + f"[新增对话]\n{transcript}"
        )
        try:
            # 摘要压缩是结构化任务：关思考（省预算、避免 reasoning 吃光 max_tokens 致空摘要）
            resp = await self.models.chat(model_id, [{"role": "user", "content": prompt}],
                                          max_tokens=1200, thinking=False)
            new_summary = resp["content"].strip()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            s.bus.publish("context.compress_failed", {"error": str(e)})
            return False
        if not new_summary:
            return False
        old_tokens = history_tokens
        s.summary = new_summary
        s.messages = recent
        await self.sessions.persist(s)
        s.bus.publish("context.compressed", {
            "before_tokens": old_tokens,
            "after_tokens": messages_tokens(s.messages) + estimate_tokens(s.summary),
            "kept_messages": len(recent),
        })
        return True