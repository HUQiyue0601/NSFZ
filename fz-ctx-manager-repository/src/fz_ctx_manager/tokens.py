"""token 估算：tiktoken 近似 + 字符启发式兜底，保守余量。"""
from __future__ import annotations

import functools


@functools.lru_cache(maxsize=1)
def _enc():
    try:
        import tiktoken

        return tiktoken.get_encoding("o200k_base")
    except Exception:
        return None


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    enc = _enc()
    if enc is not None:
        try:
            return len(enc.encode(text, disallowed_special=()))
        except Exception:
            pass
    # 启发式：CJK 约 1 字/token，ASCII 约 4 字符/token
    cjk = sum(1 for c in text if ord(c) > 0x2E7F)
    other = len(text) - cjk
    return cjk + (other + 3) // 4


def messages_tokens(messages: list[dict]) -> int:
    total = 0
    for m in messages:
        total += 4  # 消息结构开销
        content = m.get("content")
        if isinstance(content, str):
            total += estimate_tokens(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    if part.get("type") == "text":
                        total += estimate_tokens(part.get("text", ""))
                    elif part.get("type") == "image_url":
                        total += 1024  # 图片按保守固定值估
        for tc in m.get("tool_calls") or []:
            fn = tc.get("function", {})
            total += estimate_tokens(fn.get("name", "")) + estimate_tokens(fn.get("arguments", ""))
    return total