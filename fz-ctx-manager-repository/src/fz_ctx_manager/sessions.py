"""会话管理：一本书 = 一个会话。消息历史、摘要层、事件总线；JSON 落盘。"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from .books import Book
from .events import EventBus
from .storage import JsonStore


@dataclass
class Session:
    id: str
    title: str
    created_at: float
    book_id: str | None = None
    model_id: str | None = None  # 会话默认模型
    messages: list[dict] = field(default_factory=list)  # OpenAI 格式历史（含 tool 消息）
    summary: str = ""  # 滚动摘要层
    pending_subagent_results: list[dict] = field(default_factory=list)
    bus: EventBus = field(default_factory=EventBus, repr=False)
    deleted: bool = field(default=False, repr=False)  # 运行时标记，不落盘

    def to_dict(self) -> dict:
        return {
            "id": self.id, "title": self.title, "created_at": self.created_at,
            "book_id": self.book_id, "model_id": self.model_id,
            "messages": self.messages, "summary": self.summary,
            "pending_subagent_results": self.pending_subagent_results,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Session":
        s = cls(id=d["id"], title=d["title"], created_at=d.get("created_at", time.time()))
        s.book_id = d.get("book_id")
        s.model_id = d.get("model_id")
        s.messages = d.get("messages", [])
        s.summary = d.get("summary", "")
        s.pending_subagent_results = d.get("pending_subagent_results", [])
        return s

    def meta(self) -> dict:
        return {
            "id": self.id, "title": self.title, "created_at": self.created_at,
            "book_id": self.book_id, "model_id": self.model_id,
            "message_count": len(self.messages), "has_summary": bool(self.summary),
        }


class SessionManager:
    def __init__(self, store: JsonStore):
        self.store = store
        self.sessions: dict[str, Session] = {}
        self.books: dict[str, Book] = {}

    async def init(self) -> None:
        for name in self.store.list_names():
            if name.startswith("session-"):
                d = await self.store.load(name)
                if d:
                    s = Session.from_dict(d)
                    self.sessions[s.id] = s
            elif name.startswith("book-"):
                d = await self.store.load(name)
                if d:
                    b = Book.from_dict(d)
                    self.books[b.id] = b

    async def create(self, title: str, model_id: str | None = None) -> Session:
        s = Session(id=f"s-{uuid.uuid4().hex[:10]}", title=title,
                    created_at=time.time(), model_id=model_id)
        self.sessions[s.id] = s
        await self.persist(s)
        return s

    def get(self, session_id: str) -> Session:
        if session_id not in self.sessions:
            raise KeyError(session_id)
        return self.sessions[session_id]

    async def delete(self, session_id: str) -> bool:
        s = self.sessions.pop(session_id, None)
        if s is None:
            return False
        await self.store.delete(f"session-{session_id}")
        # 知识图属于会话，删会话必须一并删除，否则 graph-{sid}.json 残留
        await self.store.delete(f"graph-{session_id}")
        if s.book_id and s.book_id in self.books:
            del self.books[s.book_id]
            await self.store.delete(f"book-{s.book_id}")
        # 标记已删除：仍在运行的后台任务据此停止落盘，避免会话文件复活
        s.deleted = True
        return True

    async def attach_book(self, session_id: str, book: Book) -> None:
        s = self.get(session_id)
        # None→首书 也算变化：会话可能在导书前就被 PUT 过图（book_id=None），
        # 若只在"已有旧书"时删图，那份无主图会在首次导书后继续被当成有效成品。
        changed = s.book_id != book.id
        s.book_id = book.id
        self.books[book.id] = book
        await self.store.save(f"book-{book.id}", book.to_dict())
        await self.persist(s)
        if changed:
            # 换书必须作废该会话的知识图：否则外部程序回写的旧书成品
            # （origin=external）会被 latest_result 无条件优先返回，
            # 下游 import 判定"已有图"直接复用，agent 拿到旧书知识点与失效 chunk_id。
            await self.store.delete(f"graph-{session_id}")
            s.bus.publish("graph.invalidated", {"session_id": session_id,
                                                "reason": "book_replaced",
                                                "book_id": book.id})

    def get_book(self, session_id: str) -> Book | None:
        s = self.get(session_id)
        return self.books.get(s.book_id) if s.book_id else None

    async def persist(self, s: Session) -> None:
        if s.deleted:
            return
        await self.store.save(f"session-{s.id}", s.to_dict())

    async def append_message(self, s: Session, msg: dict) -> None:
        if s.deleted:
            return
        s.messages.append(msg)
        await self.persist(s)