"""SM-2 风格复习调度。分档语义经用户修订，见 docs/设计方案.md §6。

调度与教学排序解耦：ease 管"何时再复习"，readiness 管"现在能不能学"。
"""
from __future__ import annotations

import time

MIN_EASE = 1.3
DEFAULT_EASE = 2.5
DAY = 86400.0
#: ease 与间隔的实际上界。标准 SM-2 只约束下限，长期满分时 ease 线性增长、
#: 间隔按 ease 指数放大（实测 60 次 q=5 后 interval≈1.5e43 天），due_at 失去意义。
#: 封顶不改变递推公式与分档语义，只防止数值失控。
MAX_EASE = 3.5
MAX_INTERVAL_DAYS = 365.0


def update_sm2(ease: float, interval_days: float, reps: int, quality: int) -> tuple[float, float, int]:
    """SM-2 递推，返回 (ease, interval_days, reps)。

    q>=3 视为通过（新 q3 = 大部分正确+少量错误，按用户定义算通过）；
    q<3 重置间隔与连续次数，但 ease 仍按公式下调（不低于 MIN_EASE）。

    与标准 SM-2 的两处**有意差异**：
    1. 间隔用**本次更新后**的 ease 计算（标准算法先用旧 ease 算间隔再更新 ease）。
       这样单次作答的影响立即体现在下次间隔上，对 agent 驱动的稀疏复习更直观。
    2. ease 与间隔有上界（MAX_EASE / MAX_INTERVAL_DAYS），防长期满分导致指数爆炸。
    """
    q = max(0, min(5, int(quality)))
    ease = max(MIN_EASE, min(MAX_EASE, ease + (0.1 - (5 - q) * (0.08 + (5 - q) * 0.02))))
    if q < 3:
        return ease, 1.0, 0
    reps += 1
    if reps == 1:
        interval = 1.0
    elif reps == 2:
        interval = 6.0
    else:
        interval = max(1.0, interval_days * ease)
    return ease, min(MAX_INTERVAL_DAYS, interval), reps


def urgency(mastery: float | None, due_at: float | None, review_count: int,
            now: float | None = None) -> float:
    """复习紧迫度 ∈ [0,1]。

    未安排过复习（due_at=None）：未掌握者给中等先验，已掌握者低。
    已到期：按逾期天数饱和上升；未到期：按剩余时间衰减。
    掌握度越低、复习次数越少，同等逾期下越紧迫。
    """
    now = now if now is not None else time.time()
    m = 0.5 if mastery is None else mastery
    base = (1.0 - m) * 0.7 + 0.3 / (1.0 + review_count)
    if due_at is None:
        return max(0.0, min(1.0, base * 0.6))
    delta_days = (now - due_at) / DAY
    if delta_days >= 0:
        # 逾期：1 天即接近满紧迫，饱和避免无限增长
        time_factor = 0.6 + 0.4 * (delta_days / (1.0 + delta_days))
    else:
        # 未到期：还有很久则不急
        time_factor = 0.6 * (1.0 / (1.0 + (-delta_days) / 3.0))
    return max(0.0, min(1.0, base * time_factor))


def is_due(due_at: float | None, now: float | None = None) -> bool:
    if due_at is None:
        return False
    return (now if now is not None else time.time()) >= due_at