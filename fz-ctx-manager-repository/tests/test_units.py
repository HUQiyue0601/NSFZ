"""单元级随机样本测试：存储、token、书解析、上下文压缩切点。"""
from __future__ import annotations

import asyncio
import random

import pytest

from fz_ctx_manager.books import parse_txt_md, _split_text_chunks
from fz_ctx_manager.storage import JsonStore
from fz_ctx_manager.tokens import estimate_tokens, messages_tokens
from fz_ctx_manager.context import _safe_cut, _turn_start_indices

from conftest import rand_book_md, rand_sentence


@pytest.mark.asyncio
async def test_jsonstore_roundtrip_random(tmp_path, rng):
    store = JsonStore(tmp_path)
    payload = {"items": [rand_sentence(rng) for _ in range(rng.randint(5, 30))],
               "n": rng.randint(0, 10**6)}
    await store.save("ns", payload)
    store2 = JsonStore(tmp_path)
    loaded = await store2.load("ns")
    assert loaded == payload
    await store.delete("ns")
    assert await JsonStore(tmp_path).load("ns", default=None) is None


@pytest.mark.asyncio
async def test_jsonstore_concurrent_writes(tmp_path, rng):
    store = JsonStore(tmp_path)

    async def writer(i):
        for j in range(10):
            await store.save("shared", {"writer": i, "seq": j, "pad": rand_sentence(rng)})

    await asyncio.gather(*[writer(i) for i in range(5)])
    fresh = JsonStore(tmp_path)
    data = await fresh.load("shared")  # 新实例从磁盘读取：load 成功即文件为合法 JSON
    assert data["writer"] in range(5) and data["seq"] in range(10)
    assert isinstance(data["pad"], str) and data["pad"]


def test_estimate_tokens_monotonicish(rng):
    for _ in range(20):
        s = rand_sentence(rng, rng.randint(5, 50))
        t1 = estimate_tokens(s)
        t2 = estimate_tokens(s + " " + rand_sentence(rng, 10))
        assert t1 > 0 and t2 > t1
    assert estimate_tokens("") == 0
    cjk = "知识梳理与可视化讲解" * 10
    assert estimate_tokens(cjk) >= len(cjk) // 2


def test_split_chunks_respects_target(rng):
    text = "\n\n".join(rand_sentence(rng, rng.randint(20, 60)) for _ in range(30))
    chunks = _split_text_chunks(text, target=300)
    assert len(chunks) > 1
    for c in chunks:
        assert estimate_tokens(c) < 900  # 目标300，允许硬切余量
    # 内容无损：去掉换行后与原文逐字符一致
    assert "".join(chunks).replace("\n", "") == text.replace("\n", "")


def test_split_chunks_edge_cases():
    assert _split_text_chunks("") == []
    assert _split_text_chunks("  \n\n  ") == []
    # 超长 CJK 段走硬切分支（ASCII 随机样本覆盖不到）
    long_cjk = "知识梳理与可视化讲解" * 200
    chunks = _split_text_chunks(long_cjk, target=300)
    assert len(chunks) > 1
    assert "".join(chunks) == long_cjk
    assert all(estimate_tokens(c) < 900 for c in chunks)


def test_parse_random_md(rng):
    md, titles = rand_book_md(rng, chapters=rng.randint(2, 7))
    book, assets = parse_txt_md(md.encode(), "random.md")
    assert len(book.chapters) == len(titles)
    assert book.title == "random"
    for ch, expect in zip(book.chapters, titles):
        assert ch.title == expect
        assert ch.chunk_ids
        for cid in ch.chunk_ids:
            assert book.chunks[cid].text.strip()
    toc = book.toc()
    assert all(t in toc for t in titles)


def test_safe_cut_never_splits_tool_pairs(rng):
    # 随机构造含 tool 配对的历史（首轮强制含配对，保证覆盖）
    msgs = []
    for turn in range(rng.randint(4, 10)):
        msgs.append({"role": "user", "content": rand_sentence(rng)})
        if turn == 0 or rng.random() < 0.6:
            n = rng.randint(1, 3)
            msgs.append({"role": "assistant", "content": "", "tool_calls": [
                {"id": f"t{turn}-{i}", "type": "function",
                 "function": {"name": "x", "arguments": "{}"}} for i in range(n)]})
            for i in range(n):
                msgs.append({"role": "tool", "tool_call_id": f"t{turn}-{i}", "content": "r"})
        msgs.append({"role": "assistant", "content": rand_sentence(rng)})
    starts = _turn_start_indices(msgs)
    for k in range(1, len(starts)):
        cut = _safe_cut(msgs, starts[k])
        # 切点后第一条不能是 tool（孤儿工具结果）
        if cut < len(msgs):
            assert msgs[cut]["role"] != "tool"
        # 配对完整：切点前每个 tool_calls 的 tool 结果都在切点前
        call_ids = {tc["id"] for m in msgs[:cut] for tc in m.get("tool_calls") or []}
        result_ids = {m["tool_call_id"] for m in msgs[:cut] if m["role"] == "tool"}
        assert call_ids <= result_ids
    # 切点直接落在 tool 消息上：必须前移跳过连续 tool 段（真正行使 _safe_cut 逻辑）
    tool_indices = [i for i, m in enumerate(msgs) if m["role"] == "tool"]
    assert tool_indices
    for i in tool_indices:
        cut = _safe_cut(msgs, i)
        assert cut > i
        assert all(m["role"] == "tool" for m in msgs[i:cut])
        if cut < len(msgs):
            assert msgs[cut]["role"] != "tool"