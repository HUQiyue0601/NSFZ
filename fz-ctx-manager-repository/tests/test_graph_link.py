"""第二阶段（全书连结）的回归测试。

第一阶段逐章抽取时 prompt 要求每条边的端点都是**本章**节点，合并时 key_to_id
也每章重置，所以跨章关系既提不出来也解析不了——全书图实际是各章子图的并集。
这里锁住第二阶段的几条关键行为：跨章边能落地、端点非法要丢弃、单批失败不能
影响已完成的抽取、定标表必须与第一阶段同源。
"""
from __future__ import annotations

import json

import pytest

from fz_ctx_manager.books import parse_txt_md
from fz_ctx_manager.graph_builder import (
    EXTRACT_PROMPT,
    LINK_PROMPT,
    WEIGHT_RUBRIC,
    GraphBuilder,
)
from fz_ctx_manager.models import ModelConfig, ModelRegistry
from fz_ctx_manager.sessions import SessionManager
from fz_ctx_manager.storage import JsonStore

from conftest import MockServer, rand_book_md, rand_sentence


def _d(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


async def _build(tmp_path, rng, script: list[dict], chapters: int = 2,
                 concurrency: int = 1, context_window: int = 128_000):
    """起一个 mock 模型 + 书，跑完一次建图，返回 (task, models, srv)。

    concurrency 默认 1：节点 id 按"章节完成顺序"分配，并发会让 n1/n2 与
    甲/乙 的对应关系随机，用例就不该依赖它。
    context_window 用来驱动连结阶段的索引预算降级。
    """
    md, _authors = rand_book_md(rng, chapters=chapters)
    book, _assets = parse_txt_md(md.encode(), "link.md")
    store = JsonStore(tmp_path)
    sessions = SessionManager(store)
    s = await sessions.create("link")
    await sessions.attach_book(s.id, book)
    models = ModelRegistry(store)
    srv = MockServer(script).start()
    await models.add(ModelConfig(id="mock", name="mock", base_url=srv.base_url,
                                 context_window=context_window))
    gb = GraphBuilder(models, sessions)
    task = gb.start(s.id, "mock", concurrency=concurrency)
    await task._task
    return task, models, srv


def _labels_of(task, edge) -> set[str]:
    by_id = {n["id"]: n["label"] for n in task.result["nodes"]}
    return {by_id[edge["source"]], by_id[edge["target"]]}


@pytest.mark.asyncio
async def test_link_pass_connects_nodes_across_chapters(tmp_path, rng):
    ch1 = {"nodes": [{"key": "a", "label": "甲", "type": "concept",
                      "summary": "甲的说明", "quote": "甲的原文依据"}], "edges": []}
    ch2 = {"nodes": [{"key": "b", "label": "乙", "type": "concept",
                      "summary": "乙的说明", "quote": "乙的原文依据"}], "edges": []}
    # 同一条边重复给两次：验证"提议数"与"净新增"分开计数（去重后只算 1 条）
    link = {"edges": [
        {"source": "甲", "target": "乙", "relation": "prerequisite", "weight": 1.0, "evidence": ""},
        {"source": "甲", "target": "乙", "relation": "prerequisite", "weight": 0.5, "evidence": ""},
    ]}
    script = [
        {"match": "全书节点索引", "content": _d(link)},
        {"match": "第1章", "content": _d(ch1)},
        {"match": "第2章", "content": _d(ch2)},
    ]
    task, models, srv = await _build(tmp_path, rng, script, chapters=2)
    try:
        assert task.status == "done", task.error
        assert len(task.result["nodes"]) == 2
        assert len(task.result["edges"]) == 1, task.result["edges"]
        edge = task.result["edges"][0]
        # 端点必须分别来自不同章节 —— 这正是第一阶段做不到的事
        assert _labels_of(task, edge) == {"甲", "乙"}
        chapters = {n["sources"][0]["chapter"] for n in task.result["nodes"]}
        assert chapters == {1, 2}
        assert edge["relation"] == "prerequisite" and edge["weight"] == 1.0
        # 进度字段（供前端/运维观测第二阶段）：提议 2 条、净新增 1 条
        assert task.progress["link_proposed"] == 2
        assert task.progress["link_edges"] == 1
        assert task.progress["link_batches_done"] == task.progress["link_batches_total"]
    finally:
        await models.aclose()
        srv.stop()


@pytest.mark.asyncio
async def test_link_pass_drops_invalid_endpoints_and_normalizes(tmp_path, rng):
    ch1 = {"nodes": [{"key": "a", "label": "甲", "type": "concept", "summary": "s"}], "edges": []}
    ch2 = {"nodes": [{"key": "b", "label": "乙", "type": "concept", "summary": "s"}], "edges": []}
    link = {"edges": [
        # 端点全部用**名称**，不依赖节点 id 的分配顺序（并发下不确定）
        {"source": "n99", "target": "甲", "relation": "prerequisite", "weight": 1.0},  # 未知端点
        {"source": "甲", "target": "甲", "relation": "similar", "weight": 0.5},        # 自环
        {"source": "乙", "target": "甲", "relation": "weird_type", "weight": 0.7},      # 名称解析 + 非法关系
    ]}
    script = [
        {"match": "全书节点索引", "content": _d(link)},
        {"match": "第1章", "content": _d(ch1)},
        {"match": "第2章", "content": _d(ch2)},
    ]
    task, models, srv = await _build(tmp_path, rng, script)
    try:
        assert task.status == "done", task.error
        assert len(task.result["edges"]) == 1, task.result["edges"]
        edge = task.result["edges"][0]
        assert edge["relation"] == "relates"  # 非法关系归到兜底类型
        assert _labels_of(task, edge) == {"甲", "乙"}  # 名称端点解析成功
    finally:
        await models.aclose()
        srv.stop()


@pytest.mark.asyncio
async def test_link_pass_failure_keeps_first_phase_result(tmp_path, rng):
    ch1 = {"nodes": [{"key": "a", "label": "甲", "type": "concept", "summary": "s"}], "edges": []}
    ch2 = {"nodes": [{"key": "b", "label": "乙", "type": "concept", "summary": "s"}], "edges": []}
    script = [
        {"match": "全书节点索引", "content": "这不是 JSON，连结阶段会失败"},
        {"match": "第1章", "content": _d(ch1)},
        {"match": "第2章", "content": _d(ch2)},
    ]
    task, models, srv = await _build(tmp_path, rng, script)
    try:
        assert task.status == "done", task.error       # 第二阶段失败不能拖垮整体
        assert len(task.result["nodes"]) == 2          # 第一阶段的点还在
        assert task.result["edges"] == []
        assert task.progress.get("link_errors")        # 但错误要留痕，便于排查
    finally:
        await models.aclose()
        srv.stop()


@pytest.mark.asyncio
async def test_single_chapter_book_skips_link_pass(tmp_path, rng):
    # 单章但**两个节点**：跳过判据必须是"章节数不足"，不能靠 len(nodes)<2 蒙对
    only = {"nodes": [{"key": "a", "label": "甲", "type": "concept", "summary": "s"},
                      {"key": "b", "label": "乙", "type": "concept", "summary": "s"}],
            "edges": []}
    script = [
        {"match": "全书节点索引", "content": _d({"edges": []})},
        {"match": "第1章", "content": _d(only)},
    ]
    task, models, srv = await _build(tmp_path, rng, script, chapters=1)
    try:
        assert task.status == "done", task.error
        assert len(task.result["nodes"]) == 2
        # 单章没有跨章关系可补，不该白花一次模型调用
        assert "link_batches_total" not in task.progress
    finally:
        await models.aclose()
        srv.stop()


@pytest.mark.asyncio
async def test_link_counts_only_net_new_against_first_phase(tmp_path, rng):
    """第一阶段已有同键边时，连结阶段再提同键只算"提议"，净新增必须为 0。

    这里同时锁住两件事：`link_edges` 是去重后的净新增（不是 append 计数），
    以及跨阶段的"取最高档 + evidence 回填"。
    """
    ch1 = {"nodes": [{"key": "a", "label": "甲", "type": "concept", "summary": "s"},
                     {"key": "b", "label": "乙", "type": "concept", "summary": "s"}],
           "edges": [{"source": "a", "target": "b", "relation": "similar",
                      "weight": 0.3, "evidence": "第一阶段依据"}]}
    link = {"edges": [{"source": "甲", "target": "乙", "relation": "similar",
                       "weight": 0.9, "evidence": ""}]}
    script = [
        {"match": "全书节点索引", "content": _d(link)},
        {"match": "第1章", "content": _d(ch1)},
        {"match": "第2章", "content": _d({"nodes": [], "edges": []})},
    ]
    task, models, srv = await _build(tmp_path, rng, script)
    try:
        assert task.status == "done", task.error
        assert task.progress["link_proposed"] == 1     # 提议了 1 条
        assert task.progress["link_edges"] == 0        # 但键已存在，净新增 0
        assert len(task.result["edges"]) == 1
        edge = task.result["edges"][0]
        assert edge["weight"] == 0.9                   # 取最高档
        assert edge["evidence"] == "第一阶段依据"       # 胜者无依据 → 回填
    finally:
        await models.aclose()
        srv.stop()


@pytest.mark.asyncio
async def test_link_degrades_index_when_context_is_small(tmp_path, rng):
    """全书索引放不下时（小 context_window）必须降级，而不是把 prompt 撑爆。"""
    big1 = {"nodes": [{"key": f"a{i}", "label": f"甲{i}", "type": "concept",
                       "summary": "s"} for i in range(400)], "edges": []}
    big2 = {"nodes": [{"key": f"b{i}", "label": f"乙{i}", "type": "concept",
                       "summary": "s"} for i in range(400)], "edges": []}
    script = [
        {"match": "全书节点索引", "content": _d({"edges": []})},
        {"match": "第1章", "content": _d(big1)},
        {"match": "第2章", "content": _d(big2)},
    ]
    # 小窗口：预算 = 窗口 50%（下限 4000 token），全套索引放不下
    task, models, srv = await _build(tmp_path, rng, script, context_window=8_000)
    try:
        assert task.status == "done", task.error
        assert len(task.result["nodes"]) == 800
        assert task.progress["link_batches_total"] > 1          # 批次按预算缩小
        assert "full" not in task.progress["link_index"]        # 索引降级生效
        assert task.progress["link_index"] in {"window", "none", "window+none", "none+window"}
    finally:
        await models.aclose()
        srv.stop()


@pytest.mark.asyncio
async def test_link_refuses_ambiguous_normalized_label(tmp_path, rng):
    """归一后同名的两个节点：不能"取先出现者"错连，只能丢弃。"""
    ch1 = {"nodes": [
        {"key": "a", "label": "SVM 算法", "type": "concept", "summary": "s"},
        {"key": "b", "label": "SVM算法", "type": "concept", "summary": "s"},
        {"key": "c", "label": "丙", "type": "concept", "summary": "s"},
    ], "edges": []}
    # "SVM-算法" 既不是任何节点的精确 label，归一后又同时命中前两个节点 → 歧义
    link = {"edges": [{"source": "SVM-算法", "target": "丙", "relation": "relates", "weight": 0.5}]}
    script = [
        {"match": "全书节点索引", "content": _d(link)},
        {"match": "第1章", "content": _d(ch1)},
        {"match": "第2章", "content": _d({"nodes": [], "edges": []})},
    ]
    task, models, srv = await _build(tmp_path, rng, script)
    try:
        assert task.status == "done", task.error
        assert task.result["edges"] == []                 # 没有错连到 "SVM 算法"
        assert task.progress["link_dropped"] >= 1         # 但记了一笔丢弃
    finally:
        await models.aclose()
        srv.stop()


class _FakeModels:
    """只回放固定响应的假模型，用来单独测 _ask_json 的预算与重试逻辑。"""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls: list[int] = []

    async def chat(self, model_id, messages, **kw):  # noqa: ANN001, ANN003
        self.calls.append(kw.get("max_tokens"))
        return self.replies.pop(0)


@pytest.mark.asyncio
async def test_ask_json_retries_with_bigger_budget_on_truncation():
    """输出被截断时必须换更大预算重试，而不是当成"模型输出不合法"丢掉整章。

    实测 Waves 整书：3000 预算下 164 章有 30 章、24 个连结批次有 16 个因 JSON 在
    中间被截断而报 `Expecting ',' delimiter`。这个用例锁住重试与预算值。
    """
    from fz_ctx_manager.graph_builder import (
        GRAPH_MAX_OUTPUT_TOKENS,
        GRAPH_MAX_OUTPUT_TOKENS_RETRY,
    )

    models = _FakeModels([
        {"content": '{"nodes":[{"label":"甲"', "finish_reason": "length"},
        {"content": '{"nodes":[{"label":"甲"}]}', "finish_reason": "stop"},
    ])
    gb = GraphBuilder(models, None)
    data = await gb._ask_json("m", "p", "第1章")
    assert data == {"nodes": [{"label": "甲"}]}
    assert models.calls == [GRAPH_MAX_OUTPUT_TOKENS, GRAPH_MAX_OUTPUT_TOKENS_RETRY]


@pytest.mark.asyncio
async def test_ask_json_reports_truncation_instead_of_json_error():
    models = _FakeModels([
        {"content": '{"nodes":[', "finish_reason": "length"},
        {"content": '{"nodes":[', "finish_reason": "length"},
    ])
    gb = GraphBuilder(models, None)
    with pytest.raises(ValueError) as exc:
        await gb._ask_json("m", "p", "第7章")
    # 错误信息要指出"截断"，而不是笼统的 JSON 解析失败
    assert "截断" in str(exc.value)


@pytest.mark.asyncio
async def test_link_batch_splits_when_output_still_truncated():
    """单批输出装不下时（节点极密）必须对半拆开再试，而不是整批丢掉。"""
    nodes = [{"id": f"n{i}", "label": f"甲{i}", "type": "concept",
              "summary": "", "sources": [{"chapter": i // 4 + 1}]} for i in range(16)]
    models = _FakeModels([
        {"content": '{"edges":[', "finish_reason": "length"},          # 原始批次：截断
        {"content": '{"edges":[', "finish_reason": "length"},          # 8000 重试：截断
        {"content": '{"edges":[', "finish_reason": "length"},          # 32000 重试：截断
        # 拆成两半后：各返回一条边
        {"content": '{"edges":[{"source":"n0","target":"n1","relation":"relates","weight":0.5}]}',
         "finish_reason": "stop"},
        {"content": '{"edges":[{"source":"n8","target":"n9","relation":"relates","weight":0.5}]}',
         "finish_reason": "stop"},
    ])
    gb = GraphBuilder(models, None)
    raw = await gb._link_one("m", nodes, "n0 | 甲0", {})
    assert len(raw) == 2                       # 两半的边都回来了
    assert len(models.calls) == 5              # 3 次失败 + 2 次拆半


@pytest.mark.asyncio
async def test_link_batch_does_not_split_on_syntax_error():
    """真正的 JSON 语法错误拆小也没用，不应白白多花调用。"""
    nodes = [{"id": f"n{i}", "label": f"甲{i}", "type": "concept",
              "summary": "", "sources": []} for i in range(16)]
    models = _FakeModels([{"content": "这不是 JSON", "finish_reason": "stop"}])
    gb = GraphBuilder(models, None)
    with pytest.raises(Exception):
        await gb._link_one("m", nodes, "n0 | 甲0", {})
    assert len(models.calls) == 1


@pytest.mark.asyncio
async def test_graph_build_skips_index_like_chapters(tmp_path, rng):
    """索引/参考文献章不该参与建图：模型会把每个词条都当知识点，输出直接爆掉。"""
    from fz_ctx_manager.books import Book, Chapter, Chunk

    book = Book(id="b", title="t", format="pdf")
    # ch1 正常正文
    book.chunks["c1-1"] = Chunk(id="c1-1", chapter=1, index=1,
                                text=f"周期性运动\n{rand_sentence(rng, 20)}")
    book.chapters.append(Chapter(index=1, title="第1-4页", chunk_ids=["c1-1"]))
    # ch2 索引页：400 行「词条, 页码」，行短且都以页码结尾
    index_lines = [f"Term {i}, {i}–{i + 1}" for i in range(400)]
    book.chunks["c2-1"] = Chunk(id="c2-1", chapter=2, index=1, text="\n".join(index_lines))
    book.chapters.append(Chapter(index=2, title="第5-8页", chunk_ids=["c2-1"]))

    store = JsonStore(tmp_path)
    sessions = SessionManager(store)
    s = await sessions.create("skip")
    await sessions.attach_book(s.id, book)

    nodes = [{"key": "a", "label": "甲", "type": "concept", "summary": "s"}]
    script = [
        {"match": "全书节点索引", "content": _d({"edges": []})},
        # 只给第 1 章写脚本：第 2 章若真被送去抽取，会落到 mock 默认回复 → JSON 错
        {"match": "第1章", "content": _d({"nodes": nodes, "edges": []})},
    ]
    srv = MockServer(script).start()
    models = ModelRegistry(store)
    await models.add(ModelConfig(id="mock", name="mock", base_url=srv.base_url))
    try:
        gb = GraphBuilder(models, sessions)
        task = gb.start(s.id, "mock", concurrency=1)
        await task._task
        assert task.status == "done", task.error
        assert task.progress["chapters_skipped"] == [2]
        assert task.progress["chapters_total"] == 1
        assert task.progress["chapters_done"] == 1
        assert not task.progress.get("chapter_errors")
        assert [n["label"] for n in task.result["nodes"]] == ["甲"]
    finally:
        await models.aclose()
        srv.stop()


def test_link_prompt_reuses_first_phase_weight_rubric():
    """两个阶段必须同一把尺子：连结阶段的 prompt 要原样复用第一阶段的定标表。"""
    assert WEIGHT_RUBRIC, "未能从 EXTRACT_PROMPT 切出定标表（结构被改？）"
    for section in ("prerequisite（先修依赖）", "contains（包含/组成）",
                    "applies（应用）", "similar（知识相似度）",
                    "contrast_value（对比意义大小）", "relates（主题相关）"):
        assert section in WEIGHT_RUBRIC
    assert WEIGHT_RUBRIC in LINK_PROMPT
    assert "{index}" in LINK_PROMPT and "{batch}" in LINK_PROMPT
    assert "不要新建节点" in LINK_PROMPT
