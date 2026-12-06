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

from conftest import MockServer, rand_book_md


def _d(obj) -> str:
    return json.dumps(obj, ensure_ascii=False)


async def _build(tmp_path, rng, script: list[dict], chapters: int = 2, concurrency: int = 1):
    """起一个 mock 模型 + 两章书，跑完一次建图，返回 (task, models, srv)。

    concurrency 默认 1：节点 id 按"章节完成顺序"分配，并发会让 n1/n2 与
    甲/乙 的对应关系随机，用例就不该依赖它。
    """
    md, _authors = rand_book_md(rng, chapters=chapters)
    book, _assets = parse_txt_md(md.encode(), "link.md")
    store = JsonStore(tmp_path)
    sessions = SessionManager(store)
    s = await sessions.create("link")
    await sessions.attach_book(s.id, book)
    models = ModelRegistry(store)
    srv = MockServer(script).start()
    await models.add(ModelConfig(id="mock", name="mock", base_url=srv.base_url))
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
