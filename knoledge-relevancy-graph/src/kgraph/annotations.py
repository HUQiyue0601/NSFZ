"""节点标注：用户掌握程度/复习价值/生僻程度/已复习次数 + SM-2 调度状态。

以规范化 label 为稳定身份，重建图（node id 变化）时标注自动保留。
派生数据存本程序，不回写污染 harness 契约结构。
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field, asdict

from .contract import (MASTERY_LEVELS, VALUE_LEVELS, QUALITY_SEMANTICS,
                       norm_label, snap_level)
from .scheduler import DEFAULT_EASE, MIN_EASE, MAX_EASE, MAX_INTERVAL_DAYS, DAY, update_sm2
from .storage import JsonStore


def _safe_float(v, default: float, lo: float, hi: float) -> float:
    """把落盘读来的数值收回 [lo, hi]；非数值/NaN → default。"""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    if math.isnan(x):
        return default
    return max(lo, min(hi, x))


def _loose_bool(v) -> bool:
    """批量标注项里的布尔：字符串 "false"/"0"/"no"/"off" 视为 False。

    裸 bool("false") 是 True，会让 increment_review 误计数。
    无法识别的值按 False 处理（批量接口不因单项脏值整批失败）。
    """
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() in ("true", "1", "yes", "on")
    if isinstance(v, (int, float)):
        return v == 1
    return False


def _safe_int(v, default: int) -> int:
    try:
        return max(0, int(v))
    except (TypeError, ValueError, OverflowError):
        return default


def _opt_ts(v):
    """时间戳：None 保留，非法/NaN/inf → None。"""
    if v is None:
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


@dataclass
class Annotation:
    mastery: float | None = None          # None = 未标注，区别于 0（不会）
    review_value: float | None = None
    rarity: float | None = None
    review_count: int = 0
    ease: float = DEFAULT_EASE
    interval_days: float = 0.0
    reps: int = 0
    last_review_at: float | None = None
    due_at: float | None = None
    updated_at: float = field(default_factory=time.time)
    note: str = ""

    def public(self) -> dict:
        d = asdict(self)
        d["mastery_known"] = self.mastery is not None
        return d


class AnnotationStore:
    """一个会话一份标注表，键为规范化 label。"""

    def __init__(self, store: JsonStore):
        self.store = store
        self._cache: dict[str, dict[str, Annotation]] = {}

    async def load(self, session_id: str) -> dict[str, Annotation]:
        if session_id in self._cache:
            return self._cache[session_id]
        raw = await self.store.load(f"annot-{session_id}", default={})
        # 顶层被改坏成非 dict（列表/字符串）时降级为空表，
        # 否则 .items() 抛 AttributeError → REST 500。
        if not isinstance(raw, dict):
            raw = {}
        table: dict[str, Annotation] = {}
        known = set(Annotation.__dataclass_fields__)
        for key, item in raw.items():
            if not isinstance(item, dict):
                continue
            try:
                a = Annotation(**{k: v for k, v in item.items() if k in known})
            except TypeError:
                continue
            # 落盘可能被旧版本/手工编辑污染：把数值字段收回合法域，
            # 避免 NaN/inf 流进打分与 JSON 输出。
            a.mastery = snap_level(a.mastery, MASTERY_LEVELS)
            a.review_value = snap_level(a.review_value, VALUE_LEVELS)
            a.rarity = snap_level(a.rarity, VALUE_LEVELS)
            a.ease = _safe_float(a.ease, DEFAULT_EASE, MIN_EASE, MAX_EASE)
            a.interval_days = _safe_float(a.interval_days, 0.0, 0.0, MAX_INTERVAL_DAYS)
            a.review_count = _safe_int(a.review_count, 0)
            a.reps = _safe_int(a.reps, 0)
            a.last_review_at = _opt_ts(a.last_review_at)
            a.due_at = _opt_ts(a.due_at)
            # 上界必须是有限值：inf 会让 json.dump(allow_nan=False) 抛 ValueError → 500
            a.updated_at = _safe_float(a.updated_at, time.time(), 0.0, 4e9)
            a.note = str(a.note or "")[:500]
            table[key] = a
        self._cache[session_id] = table
        return table

    async def save(self, session_id: str) -> None:
        table = self._cache.get(session_id, {})
        await self.store.save(f"annot-{session_id}", {k: asdict(v) for k, v in table.items()})

    async def get(self, session_id: str, label: str) -> Annotation:
        table = await self.load(session_id)
        key = norm_label(label)
        if key not in table:
            table[key] = Annotation()
        return table[key]

    async def peek(self, session_id: str, label: str) -> Annotation | None:
        table = await self.load(session_id)
        return table.get(norm_label(label))

    async def annotate(self, session_id: str, label: str, *,
                       mastery=None, review_value=None, rarity=None,
                       review_count=None, quality=None, note=None,
                       increment_review: bool = False) -> Annotation:
        """更新标注。所有字段可选；不传的保持原值。

        quality 传入时走 SM-2 递推并安排下次复习；不传则只更新静态标注，
        不动 ease/interval（渐进式：没答题也能用）。
        """
        a = await self.get(session_id, label)
        # 非法值必须**保持原值**而非赋 None：snap_level 对 "abc" 返回 default=None，
        # 直接赋值会把已有标注清空（批量路径不经 dispatcher 的 _num 校验）。
        if mastery is not None:
            v = snap_level(mastery, MASTERY_LEVELS)
            if v is not None:
                a.mastery = v
        if review_value is not None:
            v = snap_level(review_value, VALUE_LEVELS)
            if v is not None:
                a.review_value = v
        if rarity is not None:
            v = snap_level(rarity, VALUE_LEVELS)
            if v is not None:
                a.rarity = v
        if review_count is not None:
            try:
                a.review_count = max(0, int(review_count))
            except (TypeError, ValueError, OverflowError):
                pass
        counted = False
        if quality is not None:
            try:
                q = max(0, min(5, int(quality)))
            except (TypeError, ValueError, OverflowError):
                q = None
            if q is not None:
                a.ease, a.interval_days, a.reps = update_sm2(
                    a.ease, a.interval_days, a.reps, q)
                a.ease = max(MIN_EASE, min(MAX_EASE, a.ease))
                a.interval_days = max(0.0, min(MAX_INTERVAL_DAYS, a.interval_days))
                now = time.time()
                a.last_review_at = now
                a.due_at = now + a.interval_days * DAY
                a.review_count += 1
                counted = True
        # quality 已记一次复习；同时传 increment_review 不得重复计数
        if increment_review and not counted:
            a.review_count += 1
        if note is not None:
            a.note = str(note)[:500]
        a.updated_at = time.time()
        await self.save(session_id)
        return a

    async def bulk(self, session_id: str, items: list[dict]) -> list[dict]:
        out = []
        for item in items:
            label = item.get("label") or item.get("node") or item.get("node_id")
            if not label:
                out.append({"error": "缺少 label/node/node_id"})
                continue
            a = await self.annotate(
                session_id, str(label),
                mastery=item.get("mastery"), review_value=item.get("review_value"),
                rarity=item.get("rarity"), review_count=item.get("review_count"),
                quality=item.get("quality"), note=item.get("note"),
                increment_review=_loose_bool(item.get("increment_review", False)))
            out.append({"label": label, **a.public()})
        return out

    async def drop_session(self, session_id: str) -> None:
        self._cache.pop(session_id, None)
        await self.store.delete(f"annot-{session_id}")


def effective_mastery(a: Annotation | None) -> float:
    """参与计算的掌握度：未标注按 0.5 先验（不等于 0）。"""
    if a is None or a.mastery is None:
        return 0.5
    return a.mastery


def quality_table() -> list[dict]:
    return [{"quality": q, "meaning": QUALITY_SEMANTICS[q]} for q in sorted(QUALITY_SEMANTICS, reverse=True)]