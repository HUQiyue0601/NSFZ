"""EPUB 解析的回归测试：不依赖 ebooklib，覆盖 spine 顺序、URL 编码和插图。"""
from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from fz_ctx_manager.books import UnsupportedBookError, parse_epub


def _epub_bytes(
    spine: str = '<itemref idref="ch2"/><itemref idref="ch1"/>',
    with_ncx: bool = False,
) -> bytes:
    ncx_item = (
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
        if with_ncx else ""
    )
    ch1_head = "<title>测试书</title>" if with_ncx else ""
    ch2_head = "<title>测试书</title>" if with_ncx else ""
    ch1_heading = "" if with_ncx else "<h1>第一章</h1>"
    ch2_heading = "" if with_ncx else "<h1>第二章</h1>"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zf.writestr(
            "META-INF/container.xml",
            """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>""",
        )
        zf.writestr(
            "OEBPS/content.opf",
            f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="bookid">test</dc:identifier>
    <dc:title>测试书</dc:title>
  </metadata>
  <manifest>
    <item id="ch1" href="Text/ch1.xhtml" media-type="application/xhtml+xml"/>
    <item id="ch2" href="Text/ch2.xhtml" media-type="application/xhtml+xml"/>
    <item id="pic" href="Images/pic%20one.png" media-type="image/png"/>
    {ncx_item}
  </manifest>
  <spine>{spine}</spine>
</package>""",
        )
        if with_ncx:
            zf.writestr(
                "OEBPS/toc.ncx",
                """<?xml version="1.0" encoding="UTF-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <navMap>
    <navPoint id="n1"><navLabel><text>第一章</text></navLabel><content src="Text/ch1.xhtml"/></navPoint>
    <navPoint id="n2"><navLabel><text>第二章</text></navLabel><content src="Text/ch2.xhtml"/></navPoint>
  </navMap>
</ncx>""",
            )
        zf.writestr(
            "OEBPS/Text/ch1.xhtml",
            f"""<html xmlns="http://www.w3.org/1999/xhtml"><head>{ch1_head}</head>
<body>{ch1_heading}<p>甲段</p></body></html>""",
        )
        zf.writestr(
            "OEBPS/Text/ch2.xhtml",
            f"""<html xmlns="http://www.w3.org/1999/xhtml"><head>{ch2_head}</head>
<body>{ch2_heading}<p>乙段</p><img src="../Images/pic%20one.png"/></body></html>""",
        )
        zf.writestr("OEBPS/Images/pic one.png", b"\x89PNG\r\n\x1a\nfake")
    return buf.getvalue()


def test_parse_epub_uses_spine_order_and_extracts_image(tmp_path: Path) -> None:
    book, assets = parse_epub(_epub_bytes(), "demo.epub", tmp_path)

    assert book.title == "测试书"
    assert book.format == "epub"
    assert [chapter.title for chapter in book.chapters] == ["第二章", "第一章"]
    assert "乙段" in book.chapter_text(book.chapters[0])
    assert "甲段" in book.chapter_text(book.chapters[1])

    assert len(assets) == 1
    asset_name, blob = next(iter(assets.items()))
    assert asset_name.startswith(book.id)
    assert blob.startswith(b"\x89PNG")
    first_chunk = book.chunks[book.chapters[0].chunk_ids[0]]
    assert asset_name in first_chunk.images


def test_parse_epub_prefers_ncx_titles_when_headings_are_missing(tmp_path: Path) -> None:
    book, _ = parse_epub(_epub_bytes(with_ncx=True), "demo.epub", tmp_path)
    assert book.title == "测试书"
    assert [chapter.title for chapter in book.chapters] == ["第二章", "第一章"]


def test_parse_epub_falls_back_to_manifest_order_without_spine(tmp_path: Path) -> None:
    book, _ = parse_epub(_epub_bytes(spine=""), "demo.epub", tmp_path)
    assert [chapter.title for chapter in book.chapters] == ["第一章", "第二章"]


def test_parse_epub_rejects_non_zip(tmp_path: Path) -> None:
    with pytest.raises(UnsupportedBookError):
        parse_epub(b"not a zip", "demo.epub", tmp_path)


def test_parse_epub_requires_container(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("mimetype", "application/epub+zip")
    with pytest.raises(UnsupportedBookError):
        parse_epub(buf.getvalue(), "demo.epub", tmp_path)
