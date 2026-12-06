"""内置工具：书内容读取、联网搜索/网页抓取、图检索客户端。子代理工具在 subagents.py 注册。"""
from __future__ import annotations

import json
import re

import httpx

from .config import settings
from .sessions import SessionManager
from .tools import Tool, ToolContext, ToolRegistry

_http: httpx.AsyncClient | None = None


def _client() -> httpx.AsyncClient:
    global _http
    if _http is None or _http.is_closed:
        _http = httpx.AsyncClient(timeout=20.0, follow_redirects=True,
                                  headers={"User-Agent": "Mozilla/5.0 (fz-ctx-manager harness)"})
    return _http


def register_builtin_tools(registry: ToolRegistry, sessions: SessionManager) -> None:
    async def read_book(args: dict, ctx: ToolContext):
        book = sessions.get_book(ctx.session_id)
        if book is None:
            return {"error": "本会话尚未导入书籍"}
        chunk_id = args.get("chunk_id")
        chapter = args.get("chapter")
        if chunk_id:
            ch = book.chunks.get(chunk_id)
            if ch is None:
                return {"error": f"片段不存在: {chunk_id}"}
            return {"chunk_id": ch.id, "chapter": ch.chapter, "page": ch.page,
                    "text": ch.text, "images": ch.images}
        if chapter is not None:
            try:
                chapter_no = int(chapter)
            except (TypeError, ValueError):
                return {"error": f"chapter 必须是整数: {chapter}", "toc": book.toc()}
            matches = [c for c in book.chapters if c.index == chapter_no]
            if not matches:
                return {"error": f"章节不存在: {chapter}", "toc": book.toc()}
            ch = matches[0]
            texts = [{"chunk_id": cid, "text": book.chunks[cid].text}
                     for cid in ch.chunk_ids if cid in book.chunks]
            return {"chapter": ch.index, "title": ch.title, "heading": ch.heading,
                    "chunks": texts}
        query = args.get("query")
        if query:
            q = query.lower()
            hits = []
            for cid, ch in book.chunks.items():
                pos = ch.text.lower().find(q)
                if pos >= 0:
                    start = max(0, pos - 150)
                    hits.append({"chunk_id": cid, "chapter": ch.chapter, "page": ch.page,
                                 "excerpt": ch.text[start:start + 400]})
                    if len(hits) >= 8:
                        break
            return {"query": query, "hits": hits}
        return {"title": book.title, "toc": book.toc()}

    registry.register(Tool(
        name="read_book",
        description="读取本会话书籍内容。无参数返回书名与目录；传 chapter（整数）读整章；传 chunk_id 读单个片段；传 query 在书内做关键词检索返回命中摘录。",
        parameters={"type": "object", "properties": {
            "chapter": {"type": "integer", "description": "章节序号"},
            "chunk_id": {"type": "string", "description": "片段 id，如 c3-2"},
            "query": {"type": "string", "description": "书内关键词检索"},
        }},
        handler=read_book,
    ))

    async def web_search(args: dict, ctx: ToolContext):
        query = args.get("query", "")
        if not query:
            return {"error": "query 必填"}
        try:
            top_k = max(1, min(int(args.get("top_k", 5)), 10))
        except (TypeError, ValueError):
            top_k = 5
        # DuckDuckGo HTML 端点，免 key
        resp = await _client().get("https://html.duckduckgo.com/html/", params={"q": query})
        resp.raise_for_status()
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(resp.text, "lxml")
        results = []
        for r in soup.select(".result")[:top_k]:
            a = r.select_one(".result__a")
            sn = r.select_one(".result__snippet")
            if a is None:
                continue
            href = a.get("href", "")
            m = re.search(r"uddg=([^&]+)", href)
            if m:
                from urllib.parse import unquote
                href = unquote(m.group(1))
            results.append({"title": a.get_text(strip=True), "url": href,
                            "snippet": sn.get_text(strip=True) if sn else ""})
        return {"query": query, "results": results}

    registry.register(Tool(
        name="web_search",
        description="联网搜索（DuckDuckGo），返回标题/URL/摘要列表。用于知识搜集与拓展。",
        parameters={"type": "object", "properties": {
            "query": {"type": "string"},
            "top_k": {"type": "integer", "description": "结果数，默认5，最大10"},
        }, "required": ["query"]},
        handler=web_search,
    ))

    async def fetch_url(args: dict, ctx: ToolContext):
        url = args.get("url", "")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            return {"error": "url 必须是 http(s)"}
        try:
            limit = max(1, min(int(args.get("max_chars", 8000)), 30000))
        except (TypeError, ValueError):
            limit = 8000
        resp = await _client().get(url)
        resp.raise_for_status()
        ctype = resp.headers.get("content-type", "")
        if "html" in ctype or "xml" in ctype:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(resp.text, "lxml")
            for tag in soup(["script", "style", "nav", "footer", "header"]):
                tag.decompose()
            text = soup.get_text("\n", strip=True)
        else:
            text = resp.text
        return {"url": url, "truncated": len(text) > limit, "text": text[:limit]}

    registry.register(Tool(
        name="fetch_url",
        description="抓取网页正文文本（去脚本/样式），默认截断到 8000 字符。",
        parameters={"type": "object", "properties": {
            "url": {"type": "string"},
            "max_chars": {"type": "integer"},
        }, "required": ["url"]},
        handler=fetch_url,
    ))

    if settings.graph_retrieval_url:
        async def graph_query(args: dict, ctx: ToolContext):
            payload = {
                "session_id": ctx.session_id,
                "query": args.get("query", ""),
                "top_k": int(args.get("top_k", 8)),
            }
            if args.get("filters"):
                payload["filters"] = args["filters"]
            resp = await _client().post(
                settings.graph_retrieval_url + "/query", json=payload,
                timeout=settings.graph_retrieval_timeout,
            )
            resp.raise_for_status()
            return resp.json()

        registry.register(Tool(
            name="graph_query",
            description="查询外部知识连通图检索服务：按自然语言 query 返回相关节点/边/原文片段。契约见 docs/外部对接契约.md。",
            parameters={"type": "object", "properties": {
                "query": {"type": "string"},
                "top_k": {"type": "integer"},
                "filters": {"type": "object", "description": "可选：node_types/chapters 过滤"},
            }, "required": ["query"]},
            handler=graph_query,
        ))