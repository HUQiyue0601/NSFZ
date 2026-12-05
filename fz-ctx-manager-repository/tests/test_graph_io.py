"""本次新增 harness 能力的随机样本测试：真实出处定位 / 外部图回写 / 内容指纹。

此前 locate_chunk / put_external / graph_content_hash / quote 字段无任何测试覆盖。
"""
from __future__ import annotations

import asyncio
import json
import random

import pytest

from fz_ctx_manager.books import parse_txt_md
from fz_ctx_manager.graph_builder import (RELATION_WEIGHTS, NODE_TYPES,
                                          graph_content_hash, locate_chunk,
                                          normalize_weight)

from conftest import rand_book_md, rand_sentence


def _book_with_terms(rng, nch=4, pad_paras=14, pad_len=150):
    """随机书：每章多段填充，术语埋在非章首位置。"""
    lines, targets = [], {}
    for ch in range(1, nch + 1):
        lines.append(f"# Chapter {ch}")
        for _ in range(pad_paras):
            lines.append("".join(rng.choice("知识梳理可视化讲解算法图谱结构")
                                 for _ in range(pad_len)))
        term = f"术语{ch}号"
        lines.append(f"这里定义{term}：它表示某种映射关系，用于后续推导。")
        for _ in range(6):
            lines.append("".join(rng.choice("上下文段落填充文字内容")
                                 for _ in range(pad_len)))
        targets[ch] = term
    book, _ = parse_txt_md("\n\n".join(lines).encode(), "p.md")
    return book, targets


def test_locate_chunk_finds_real_source(rng):
    hit = fell_back = 0
    for seed in range(8):
        r = random.Random(seed)
        book, targets = _book_with_terms(r)
        for ch, term in targets.items():
            first = next(c for c in book.chapters if c.index == ch).chunk_ids[0]
            cid = locate_chunk(book, ch, term, f"这里定义{term}：它表示某种映射关系")
            assert cid in book.chunks, "返回的 chunk_id 必须真实存在"
            if term in book.chunks[cid].text:
                hit += 1
            if cid == first:
                fell_back += 1
    assert hit >= 24, f"真实命中过少: {hit}"
    assert fell_back == 0, f"不应落回章首: {fell_back}"


def test_locate_chunk_robust_to_quote_noise(rng):
    r = random.Random(3)
    book, targets = _book_with_terms(r)
    t = targets[2]
    variants = [
        f"这里定义{t}：它表示某种映射关系",
        f"这里定义 {t} ：\n它表示某种 映射关系",
        f"这里定义{t}:它表示某种映射关系",
        f"这里定义{t}：它表示某种映射关系,并且被广泛使用于各种场景之中",
        None,
    ]
    for q in variants:
        cid = locate_chunk(book, 2, t, q)
        assert cid in book.chunks
        assert t in book.chunks[cid].text, f"变体未命中: {q!r}"


def test_locate_chunk_missing_chapter_and_ghost_ids(rng):
    r = random.Random(1)
    book, _ = _book_with_terms(r, nch=2)
    assert locate_chunk(book, 999, "任意", None) is None
    # chunk_ids 含不存在的 id：兜底不得返回幽灵 id
    ch = book.chapters[0]
    real = [cid for cid in ch.chunk_ids if cid in book.chunks]
    ch.chunk_ids = ["ghost-1", "ghost-2"] + real
    cid = locate_chunk(book, ch.index, "找不到的词xyz", "完全不匹配的引用")
    assert cid in book.chunks, f"兜底返回了不存在的 chunk: {cid}"
    # 全部为幽灵 id → None，而非崩溃或幽灵值
    ch.chunk_ids = ["ghost-1", "ghost-2"]
    assert locate_chunk(book, ch.index, "x", None) is None


def test_content_hash_order_and_meta_invariant(rng):
    for _ in range(60):
        n = rng.randint(2, 12)
        nodes = [{"id": f"n{i}", "label": f"K{i}", "type": "concept", "summary": f"s{i}"}
                 for i in range(n)]
        edges = []
        for _ in range(n * 2):
            a, b = rng.randrange(n), rng.randrange(n)
            if a == b:
                continue
            rel = rng.choice(list(RELATION_WEIGHTS))
            edges.append({"source": f"n{a}", "target": f"n{b}", "relation": rel,
                          "weight": normalize_weight(rel, rng.random())})
        g = {"nodes": nodes, "edges": edges}
        h1 = graph_content_hash(g)
        g2 = {"nodes": list(reversed(nodes)), "edges": list(reversed(edges)),
              "origin": "external", "updated_at": 123.0}
        assert graph_content_hash(g2) == h1
        if edges:
            g3 = json.loads(json.dumps(g))
            rel = g3["edges"][0]["relation"]
            alt = [w for w in RELATION_WEIGHTS[rel] if w != g3["edges"][0]["weight"]]
            if alt:
                g3["edges"][0]["weight"] = alt[0]
                assert graph_content_hash(g3) != h1


@pytest.mark.asyncio
async def test_put_external_validates_and_normalizes(data_dir, rng):
    from fz_ctx_manager.app import create_app
    import httpx
    app = create_app(data_dir)
    state = app.state.fz
    await state.init()
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            sid = (await c.post("/api/sessions", json={"title": "g"})).json()["id"]
            n = rng.randint(3, 10)
            nodes = [{"id": f"n{i}", "label": f"概念{i}", "type": "concept",
                      "summary": rand_sentence(rng, 4),
                      "sources": [{"chapter": 1, "chunk_id": "c1-1"}]} for i in range(n)]
            edges = [{"source": "n0", "target": "n1", "relation": "prerequisite",
                      "weight": 0.87, "evidence": "依据"}]
            r = await c.put(f"/api/sessions/{sid}/graph", json={"nodes": nodes, "edges": edges})
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["origin"] == "external" and body["content_hash"]
            got = (await c.get(f"/api/sessions/{sid}/graph")).json()
            assert got["origin"] == "external"
            assert got["edges"][0]["weight"] == 1.0      # 0.87 → 最近档
            assert got["content_hash"] == body["content_hash"]
            # 非法结构 422
            for bad in [{"nodes": [], "edges": []},
                        {"nodes": [{"id": "a", "label": "A"}],
                         "edges": [{"source": "a", "target": "zz", "relation": "relates"}]},
                        {"nodes": [{"id": "a", "label": "X"}, {"id": "b", "label": " x "}],
                         "edges": []},
                        # null/bool 不得被 str() 转成 "None"/"True" 混进图
                        {"nodes": [{"id": None, "label": "A"}], "edges": []},
                        {"nodes": [{"id": "a", "label": None}], "edges": []},
                        {"nodes": [{"id": True, "label": "A"}], "edges": []}]:
                rr = await c.put(f"/api/sessions/{sid}/graph", json=bad)
                assert rr.status_code == 422, bad
    finally:
        await state.aclose()


@pytest.mark.asyncio
async def test_book_replacement_invalidates_graph(data_dir, rng):
    """换书必须作废知识图：否则外部回写的旧书成品会被优先返回，
    下游 import 判定"已有图"直接复用，agent 拿到旧书知识点与失效 chunk_id。"""
    from fz_ctx_manager.app import create_app
    from fz_ctx_manager.books import parse_txt_md
    import httpx
    app = create_app(data_dir)
    state = app.state.fz
    await state.init()
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            sid = (await c.post("/api/sessions", json={"title": "g"})).json()["id"]
            md1, _ = rand_book_md(rng, chapters=2)
            r = await c.post(f"/api/sessions/{sid}/book",
                             files={"file": ("old.md", md1.encode(), "text/markdown")})
            assert r.status_code == 200, r.text
            nodes = [{"id": "old1", "label": "旧书知识点", "type": "concept",
                      "summary": "", "sources": [{"chapter": 1, "chunk_id": "c1-1"}]}]
            assert (await c.put(f"/api/sessions/{sid}/graph",
                                json={"nodes": nodes, "edges": []})).status_code == 200
            got = (await c.get(f"/api/sessions/{sid}/graph")).json()
            assert got.get("origin") == "external"
            # 换书
            md2, _ = rand_book_md(rng, chapters=3)
            r2 = await c.post(f"/api/sessions/{sid}/book",
                              files={"file": ("new.md", md2.encode(), "text/markdown")})
            assert r2.status_code == 200, r2.text
            after = (await c.get(f"/api/sessions/{sid}/graph")).json()
            assert after.get("status") in ("none", "running"), after
            assert not after.get("nodes"), f"旧书图未作废: {after}"
    finally:
        await state.aclose()


@pytest.mark.asyncio
async def test_running_build_cancelled_on_book_swap(data_dir, rng):
    """换书竞态：旧书建图仍在跑时换书，旧任务不得把旧书图写回覆盖新书。

    仅删落盘文件不够——running 任务跑完仍会 save。必须取消 + 落盘前校验 book_id。
    """
    from fz_ctx_manager.app import create_app
    import httpx
    app = create_app(data_dir)
    state = app.state.fz
    await state.init()
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            sid = (await c.post("/api/sessions", json={"title": "g"})).json()["id"]
            md1, _ = rand_book_md(rng, chapters=2)
            await c.post(f"/api/sessions/{sid}/book",
                         files={"file": ("old.md", md1.encode(), "text/markdown")})
            old_book_id = state.sessions.get(sid).book_id

            # 造一个慢模型：每章 sleep，保证换书发生在建图中途
            class SlowModels:
                def first_id(self): return "m1"
                def get(self, mid): return object()
                async def chat(self, *a, **kw):
                    await asyncio.sleep(0.3)
                    return {"content": json.dumps({
                        "nodes": [{"key": "k", "label": "旧书知识点", "type": "concept",
                                   "summary": "old"}], "edges": []}, ensure_ascii=False)}

            state.graph.models = SlowModels()
            task = state.graph.start(sid, model_id=None, concurrency=1)
            # 注册一个假模型配置以通过 start 的校验
            assert task.book_id == old_book_id
            await asyncio.sleep(0.05)
            assert task.status == "running"

            md2, _ = rand_book_md(rng, chapters=3)
            # 直接调 attach_book 而非 POST /book：绕开路由层的主动 cancel，
            # 单独检验 _execute 的换书守卫（否则路由 cancel 会掩盖守卫失效）。
            from fz_ctx_manager.books import parse_txt_md
            new_book, _ = parse_txt_md(md2.encode(), "new.md")
            await state.sessions.attach_book(sid, new_book)
            # 等旧任务收尾
            for _ in range(100):
                if task.status != "running":
                    break
                await asyncio.sleep(0.05)
            assert task.status in ("cancelled", "error"), task.status
            assert task.result is None, "旧书结果不得保留"
            assert task.error, "取消必须带原因，否则等待方只能报'未给出原因'"
            got = (await c.get(f"/api/sessions/{sid}/graph")).json()
            assert not got.get("nodes"), f"旧书图复活: {got}"
            # 模拟重启：新建 GraphBuilder 读落盘
            from fz_ctx_manager.graph_builder import GraphBuilder
            gb2 = GraphBuilder(state.models, state.sessions)
            after = await gb2.latest_result(sid)
            assert after is None or not after.get("nodes"), f"重启后返回旧书图: {after}"
    finally:
        await state.aclose()


@pytest.mark.asyncio
async def test_all_chapters_failed_marks_error_not_done(data_dir, rng):
    """全章抽取失败必须标 error，不能 done+nodes=[]（否则下游反复重建烧额度）。"""
    from fz_ctx_manager.app import create_app
    import httpx
    app = create_app(data_dir)
    state = app.state.fz
    await state.init()
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            sid = (await c.post("/api/sessions", json={"title": "g"})).json()["id"]
            md, _ = rand_book_md(rng, chapters=2)
            await c.post(f"/api/sessions/{sid}/book",
                         files={"file": ("b.md", md.encode(), "text/markdown")})

            class FailingModels:
                def first_id(self): return "m1"
                def get(self, mid): return object()
                async def chat(self, *a, **kw):
                    raise RuntimeError("模型鉴权失败")

            state.graph.models = FailingModels()
            task = state.graph.start(sid, model_id=None, concurrency=2)
            for _ in range(100):
                if task.status != "running":
                    break
                await asyncio.sleep(0.02)
            assert task.status == "error", task.status
            assert task.result is None
            got = (await c.get(f"/api/sessions/{sid}/graph")).json()
            assert got.get("status") != "done" or not got.get("nodes"), got
    finally:
        await state.aclose()


@pytest.mark.asyncio
async def test_late_external_put_of_old_book_rejected(data_dir, rng):
    """延迟回写：换书后才 PUT 旧书成品，必须拒收，不得伪装成新书图。"""
    from fz_ctx_manager.app import create_app
    import httpx
    app = create_app(data_dir)
    state = app.state.fz
    await state.init()
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            sid = (await c.post("/api/sessions", json={"title": "g"})).json()["id"]
            md1, _ = rand_book_md(rng, chapters=2)
            await c.post(f"/api/sessions/{sid}/book",
                         files={"file": ("a.md", md1.encode(), "text/markdown")})
            bid_a = state.sessions.get(sid).book_id
            old_payload = {"book": {"title": "书A", "book_id": bid_a},
                           "nodes": [{"id": "o1", "label": "OldNode", "type": "concept",
                                      "summary": "", "sources": []}], "edges": []}
            assert (await c.put(f"/api/sessions/{sid}/graph", json=old_payload)).status_code == 200
            # 换书
            md2, _ = rand_book_md(rng, chapters=3)
            await c.post(f"/api/sessions/{sid}/book",
                         files={"file": ("b.md", md2.encode(), "text/markdown")})
            # 延迟 PUT 旧书图 → 必须拒收
            r = await c.put(f"/api/sessions/{sid}/graph", json=old_payload)
            assert r.status_code == 422, f"旧书图被接受: {r.status_code} {r.text}"
            got = (await c.get(f"/api/sessions/{sid}/graph")).json()
            assert not got.get("nodes"), f"旧书图复活: {got}"
            # 不带 book_id 的 payload 仍按当前书绑定（向后兼容），标题取当前书
            anon = {"nodes": [{"id": "n1", "label": "NewNode", "type": "concept",
                               "summary": "", "sources": []}], "edges": []}
            r2 = await c.put(f"/api/sessions/{sid}/graph", json=anon)
            assert r2.status_code == 200
            got2 = (await c.get(f"/api/sessions/{sid}/graph")).json()
            assert got2["book"]["book_id"] == state.sessions.get(sid).book_id
            assert got2["book"]["title"] != "书A", "标题不得沿用旧书"
    finally:
        await state.aclose()


@pytest.mark.asyncio
async def test_first_book_upload_invalidates_preexisting_graph(data_dir, rng):
    """会话在导书前被 PUT 过图（book_id=None），首次导书也必须作废它。"""
    from fz_ctx_manager.app import create_app
    import httpx
    app = create_app(data_dir)
    state = app.state.fz
    await state.init()
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            sid = (await c.post("/api/sessions", json={"title": "g"})).json()["id"]
            # 还没导书就 PUT
            payload = {"nodes": [{"id": "x1", "label": "无主节点", "type": "concept",
                                  "summary": "", "sources": []}], "edges": []}
            assert (await c.put(f"/api/sessions/{sid}/graph", json=payload)).status_code == 200
            md, _ = rand_book_md(rng, chapters=2)
            r = await c.post(f"/api/sessions/{sid}/book",
                             files={"file": ("first.md", md.encode(), "text/markdown")})
            assert r.status_code == 200, r.text
            got = (await c.get(f"/api/sessions/{sid}/graph")).json()
            assert not got.get("nodes"), f"首书导入未作废无主图: {got}"
            # 带 book_id 的图在"当前无书"时也应拒收
            sid2 = (await c.post("/api/sessions", json={"title": "g2"})).json()["id"]
            r2 = await c.put(f"/api/sessions/{sid2}/graph",
                             json={"book": {"book_id": "ghost"}, **payload})
            assert r2.status_code == 422, r2.text
    finally:
        await state.aclose()


@pytest.mark.asyncio
async def test_delete_session_removes_graph_and_tasks(data_dir, rng):
    from fz_ctx_manager.app import create_app
    import httpx
    app = create_app(data_dir)
    state = app.state.fz
    await state.init()
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            sid = (await c.post("/api/sessions", json={"title": "g"})).json()["id"]
            payload = {"nodes": [{"id": "d1", "label": "D", "type": "concept",
                                  "summary": "", "sources": []}], "edges": []}
            await c.put(f"/api/sessions/{sid}/graph", json=payload)
            from fz_ctx_manager.graph_builder import GraphBuildTask
            state.graph.tasks["gb-x"] = GraphBuildTask(
                id="gb-x", session_id=sid, model_id="m", status="done", book_id="b")
            assert (await c.delete(f"/api/sessions/{sid}")).status_code == 200
            assert not (state.store.root / f"graph-{sid}.json").exists(), "图文件残留"
            assert "gb-x" not in state.graph.tasks, "任务未清理"
    finally:
        await state.aclose()


@pytest.mark.asyncio
async def test_finished_tasks_pruned_running_kept(data_dir, rng):
    """终态任务按会话裁剪，running 永不裁剪；latest_result 只看本会话。"""
    from fz_ctx_manager.app import create_app
    from fz_ctx_manager.graph_builder import GraphBuilder, GraphBuildTask
    import httpx
    app = create_app(data_dir)
    state = app.state.fz
    await state.init()
    try:
        gb = state.graph
        sid = "sess-a"
        # 手工塞入超量终态任务 + 一个 running
        for i in range(12):
            t = GraphBuildTask(id=f"gb-old{i}", session_id=sid, model_id="m",
                               status="done", created_at=float(i), book_id="b1")
            gb.tasks[t.id] = t
        run = GraphBuildTask(id="gb-run", session_id=sid, model_id="m",
                             status="running", created_at=99.0, book_id="b1")
        gb.tasks[run.id] = run
        other = GraphBuildTask(id="gb-other", session_id="sess-b", model_id="m",
                               status="done", created_at=50.0, book_id="b2")
        gb.tasks[other.id] = other
        gb._prune_finished(sid)
        mine = [t for t in gb.tasks.values() if t.session_id == sid and t.status != "running"]
        assert len(mine) == GraphBuilder.KEEP_FINISHED_PER_SESSION, len(mine)
        # 终态后也裁剪：只在 start 前裁会让顺序建图累积到 KEEP+1
        for i in range(8):
            t = GraphBuildTask(id=f"gb-seq{i}", session_id="sess-seq", model_id="m",
                               status="done", created_at=float(i), book_id="b1")
            gb.tasks[t.id] = t
            gb._prune_finished("sess-seq")
        seq = [t for t in gb.tasks.values() if t.session_id == "sess-seq"]
        assert len(seq) <= GraphBuilder.KEEP_FINISHED_PER_SESSION, len(seq)
        assert "gb-run" in gb.tasks, "running 不得被裁剪"
        assert "gb-other" in gb.tasks, "其他会话不得被裁剪"
        # 保留的是最近的
        assert {t.id for t in mine} == {f"gb-old{i}" for i in range(7, 12)}
    finally:
        await state.aclose()


@pytest.mark.asyncio
async def test_external_graph_preferred_over_build(data_dir, rng):
    from fz_ctx_manager.app import create_app
    import httpx
    app = create_app(data_dir)
    state = app.state.fz
    await state.init()
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            sid = (await c.post("/api/sessions", json={"title": "g"})).json()["id"]
            nodes = [{"id": "e1", "label": "外部节点", "type": "concept", "summary": "",
                      "sources": []}]
            r = await c.put(f"/api/sessions/{sid}/graph", json={"nodes": nodes, "edges": []})
            assert r.status_code == 200
            got = (await c.get(f"/api/sessions/{sid}/graph")).json()
            assert got["nodes"][0]["id"] == "e1" and got["origin"] == "external"
    finally:
        await state.aclose()