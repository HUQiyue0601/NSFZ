"""目录（toc）瘦身与 PDF 章标题提取的回归测试。

背景：目录会被拼进 system prompt，并在**每个 agent step** 重发一次；PDF 按页聚合
出来的章名是「第13-16页」这种页范围，对模型没有导航价值。这两件事都是成本/可用性
问题，但很难从接口层看出来，所以单独锁住。
"""
from __future__ import annotations

from fz_ctx_manager.books import Book, Chapter, Chunk, parse_txt_md

from conftest import rand_book_md, rand_sentence, rand_word


def _page_range_book(rng, n_chapters: int, header: str = "") -> Book:
    """造一本"页范围章名"的书（模拟 PDF 解析产物）。

    ``header`` 非空时每章首行都放同一行，用于验证运行页眉会被识别成样板行。
    """
    book = Book(id="b", title="t", format="pdf")
    for i in range(1, n_chapters + 1):
        cid = f"c{i}-1"
        lines = ([header] if header else []) + [rand_sentence(rng, rng.randint(8, 20))]
        book.chunks[cid] = Chunk(id=cid, chapter=i, index=1, text="\n".join(lines))
        book.chapters.append(
            Chapter(index=i, title=f"第{i * 4 - 3}-{i * 4}页", chunk_ids=[cid])
        )
    return book


def test_pdf_headings_skip_running_header_and_keep_cjk(rng):
    header = "BERKELEY PHYSICS COURSE VOLUME 3"
    book = _page_range_book(rng, rng.randint(6, 12), header=header)
    cjk_line = f"{rng.randint(1, 9)}.{rng.randint(1, 9)} 简谐振动"
    book.chunks["c1-1"].text = f"{header}\n{cjk_line}\n{rand_sentence(rng)}"
    book.assign_headings()

    heads = [ch.heading for ch in book.chapters]
    # 每章都出现的运行页眉必须被当成样板行，不能变成目录标题
    assert all(header.lower() not in h.lower() for h in heads), heads
    # 节号开头的中文短标题不能被"词数≥2 / 字母占比"判据误杀
    assert heads[0] == cjk_line
    toc = book.toc()
    assert "token" not in toc and "片段" not in toc
    assert len(toc.splitlines()) == len(book.chapters)


def test_index_section_detection():
    """索引/参考文献的判据：行多、几乎每行以页码结尾、行普遍很短。"""
    from fz_ctx_manager.books import looks_like_index_section

    index_text = "\n".join(f"Term {i}, {i}–{i + 1}" for i in range(400))
    assert looks_like_index_section(index_text) is True

    prose = "\n".join(
        "The wave equation describes how a disturbance propagates through a medium; "
        "its solutions are superpositions of harmonic travelling waves." for _ in range(300))
    assert looks_like_index_section(prose) is False

    # 行数不够（正文里常见的短列表）不该被误判
    short_list = "\n".join(f"Term {i}, {i}–{i + 1}" for i in range(120))
    assert looks_like_index_section(short_list) is False


def test_from_dict_backfills_heading_but_never_persists_it(rng):
    n = rng.randint(3, 8)
    chapters, chunks = [], {}
    for i in range(1, n + 1):
        cid = f"c{i}-1"
        # 节号保证各章标题互不相同（去重逻辑会把重名的退回页范围）
        title = f"{i}.1 {rand_word(rng).capitalize()} {rand_word(rng).capitalize()}"
        chapters.append({"index": i, "title": f"第{i * 4 - 3}-{i * 4}页", "chunk_ids": [cid]})
        chunks[cid] = {"id": cid, "chapter": i, "index": 1, "page": i * 4 - 3,
                       "text": f"{title}\n{rand_sentence(rng)}", "images": []}
    legacy = {"id": "b", "title": "t", "format": "pdf",
              "chapters": chapters, "chunks": chunks}

    book = Book.from_dict(legacy)
    assert all(ch.heading for ch in book.chapters), [ch.heading for ch in book.chapters]
    # heading 是派生字段：落盘会让旧版代码 Chapter(**c) 直接 TypeError，故不落盘
    dumped = book.to_dict()
    assert all("heading" not in c for c in dumped["chapters"])
    # 重新读回去仍能得到同样的目录
    assert Book.from_dict(dumped).toc() == book.toc()


def test_toc_is_slim_and_does_not_estimate_tokens(monkeypatch, rng):
    from fz_ctx_manager import books as books_mod

    md, titles = rand_book_md(rng, chapters=rng.randint(2, 6))
    book, _ = parse_txt_md(md.encode(), "random.md")  # 解析阶段允许用 estimate_tokens

    def boom(*args, **kwargs):
        raise AssertionError("toc() 不应再对每个片段重跑 token 估算（每步都会调）")

    monkeypatch.setattr(books_mod, "estimate_tokens", boom)
    toc = book.toc()
    lines = toc.splitlines()
    assert len(lines) == len(book.chapters)
    for line, ch in zip(lines, book.chapters):
        assert line == f"第{ch.index}章 {ch.title}"
    assert all(t in toc for t in titles)
    assert "token" not in toc and "片段" not in toc
