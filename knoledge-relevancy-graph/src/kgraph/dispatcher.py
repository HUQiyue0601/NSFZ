"""工具执行分发：把 agent 调用映射到 Service。错误以结构化形式回填，不抛裸异常。"""
from __future__ import annotations

import asyncio

from .config import settings
from .service import Service
from .tools import help_payload, tool_specs


class ToolError(ValueError):
    pass


def _req(args: dict, key: str):
    v = args.get(key)
    if v is None or (isinstance(v, str) and not v.strip()):
        raise ToolError(f"缺少必填参数: {key}")
    return v


def _int(args: dict, key: str, default: int) -> int:
    """整数参数：缺失/None 用默认；可解析的字符串（"1"）接受；否则明确报错。

    agent 常把数字传成字符串，静默当 0 会返回空结果且无从察觉。
    """
    v = args.get(key, default)
    if v is None:
        return default
    if isinstance(v, bool):
        raise ToolError(f"{key} 必须是整数，收到布尔值")
    try:
        return int(v)
    except (TypeError, ValueError, OverflowError):
        # inf/nan 会抛 OverflowError/ValueError，不捕获就落到泛兜底，
        # 错误信息变成 "OverflowError: ..." 而非参数名，agent 无从修正。
        raise ToolError(f"{key} 必须是整数，收到: {v!r}")


_TRUE_WORDS = {"true", "1", "yes", "on"}
_FALSE_WORDS = {"false", "0", "no", "off"}


def _bool(args: dict, key: str, default: bool) -> bool:
    """布尔参数：接受真 bool 与常见字符串写法，其余明确报错。

    裸 bool("false") 是 True——agent 把布尔传成字符串时，
    force_build:"false" 会真的重新建图烧 LLM 额度，直接违背幂等/防浪费设计。
    """
    v = args.get(key, default)
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)) and v in (0, 1):
        return bool(v)
    if isinstance(v, str):
        s = v.strip().lower()
        if s in _TRUE_WORDS:
            return True
        if s in _FALSE_WORDS:
            return False
    raise ToolError(f"{key} 必须是布尔值（true/false），收到: {v!r}")


def _num(args: dict, key: str):
    """数值参数：缺失/None 返回 None（表示不筛）；字符串数字接受；否则报错。"""
    v = args.get(key)
    if v is None:
        return None
    if isinstance(v, bool):
        raise ToolError(f"{key} 必须是数值，收到布尔值")
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ToolError(f"{key} 必须是数值，收到: {v!r}")
    if f != f or f in (float("inf"), float("-inf")):
        raise ToolError(f"{key} 必须是有限数值")
    return f


class Dispatcher:
    def __init__(self, service: Service, prefix: str | None = None):
        self.service = service
        self.prefix = prefix or settings.tool_prefix

    def specs(self) -> list[dict]:
        return tool_specs(self.prefix)

    async def call(self, name: str, args: dict) -> dict:
        # harness 注册时加 frontend_ 前缀，本程序自身又带 kg_ 前缀，
        # 回调名可能是 frontend_kg_help / kg_help / help，需逐层剥净。
        short = str(name or "")
        changed = True
        while changed:
            changed = False
            for pre in ("frontend_", f"{self.prefix}_"):
                if short.startswith(pre) and len(short) > len(pre):
                    short = short[len(pre):]
                    changed = True
        args = args if isinstance(args, dict) else {}
        try:
            return await self._dispatch(short, args)
        except ToolError as e:
            return {"error": str(e)}
        except KeyError as e:
            key = e.args[0] if e.args else "?"
            return {"error": f"会话尚未入库图: {key}",
                    "hint": f"先调用 {self.prefix}_import(session_id=...)"}
        except asyncio.CancelledError:
            raise
        except Exception as e:
            return {"error": f"{type(e).__name__}: {e}"}

    async def _dispatch(self, short: str, args: dict) -> dict:
        s = self.service
        if short == "help":
            return help_payload(args.get("topic", "overview"), settings.algo.as_dict())
        if short == "import":
            sid = _req(args, "session_id")
            return await s.import_session(
                sid, force_build=_bool(args, "force_build", False),
                push_back=_bool(args, "push_back", True),
                wait=_bool(args, "wait", True))
        if short == "list_chapters":
            return await s.list_chapters(_req(args, "session_id"))
        if short == "list_nodes":
            sid = _req(args, "session_id")
            chapter = args.get("chapter")
            return await s.list_nodes(
                sid, chapter=None if chapter is None else _int(args, "chapter", 0),
                node_types=args.get("node_types"),
                mastery_min=_num(args, "mastery_min"), mastery_max=_num(args, "mastery_max"),
                unannotated_only=_bool(args, "unannotated_only", False),
                review_value_min=_num(args, "review_value_min"),
                rarity_min=_num(args, "rarity_min"),
                due_only=_bool(args, "due_only", False),
                sort_by=args.get("sort_by", "chapter"),
                limit=_int(args, "limit", 100), offset=_int(args, "offset", 0))
        if short == "get_node":
            return await s.get_node(_req(args, "session_id"), _req(args, "node"),
                                    with_neighbors=_bool(args, "with_neighbors", True))
        if short == "annotate":
            sid = _req(args, "session_id")
            items = args.get("items")
            if items:
                if not isinstance(items, list):
                    raise ToolError("items 必须是数组")
                return await s.annotate_bulk(sid, items)
            node = _req(args, "node")
            rc = args.get("review_count")
            q = args.get("quality")
            return await s.annotate(
                sid, node, mastery=_num(args, "mastery"),
                review_value=_num(args, "review_value"), rarity=_num(args, "rarity"),
                review_count=None if rc is None else _int(args, "review_count", 0),
                quality=None if q is None else _int(args, "quality", 0),
                note=args.get("note"),
                increment_review=_bool(args, "increment_review", False))
        if short == "retrieve":
            sid = _req(args, "session_id")
            origin = _req(args, "origin")
            return await s.retrieve(sid, origin, mode=args.get("mode", "learn"),
                                    top_k=_int(args, "top_k", 8),
                                    filters=args.get("filters"))
        raise ToolError(f"未知工具: {short}")