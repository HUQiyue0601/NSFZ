"""全书知识连通图构建：异步任务，逐章模型抽取知识点/关系 → 汇总去重 → 标准 JSON。

产物契约见 docs/外部对接契约.md。图算法在外部程序，这里只负责编排+抽取。
"""
from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from dataclasses import dataclass, field

from .models import ModelRegistry
from .sessions import SessionManager

EXTRACT_PROMPT = """从下面的书籍章节中抽取知识点与关系，输出严格 JSON（不要 markdown 代码块）：
{"nodes":[{"key":"简短唯一英文或拼音标识","label":"知识点名","type":"concept|definition|example|theorem|method|other","summary":"一句话解释"}],
 "edges":[{"source":"节点key","target":"节点key","relation":"prerequisite|contains|contrasts|applies|relates","evidence":"原文依据短句"}]}
要求：只抽取本章节确有内容的知识点；每章 3-15 个节点为宜；edges 的 source/target 必须是本次输出的节点 key。

章节：第{chapter}章 {title}
内容：
{text}"""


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
                    resp = await self.models.chat(task.model_id, [{"role": "user", "content": prompt}], max_tokens=3000)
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
                            all_edges.append({"source": src, "target": dst,
                                              "relation": e.get("relation", "relates"),
                                              "weight": 1.0,
                                              "evidence": str(e.get("evidence", ""))[:300]})
                    task.progress["chapters_done"] += 1
                s.bus.publish("graph_build.progress", {"task_id": task.id, **task.progress})

        try:
            await asyncio.gather(*[do_chapter(ch) for ch in book.chapters])
            # 跨章去重边
            seen = set()
            edges = []
            for e in all_edges:
                k = (e["source"], e["target"], e["relation"])
                if k not in seen:
                    seen.add(k)
                    edges.append(e)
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
        return await self.sessions.store.load(f"graph-{session_id}")