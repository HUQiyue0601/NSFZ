"""书籍解析入库：EPUB / PDF / TXT / Markdown → 章节 → 片段（含插图资产）。"""
from __future__ import annotations

import base64
import io
import re
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path

from .tokens import estimate_tokens

CHUNK_TARGET_TOKENS = 800


@dataclass
class Chunk:
    id: str
    chapter: int
    index: int
    text: str
    page: int | None = None
    images: list[str] = field(default_factory=list)  # 资产文件名


@dataclass
class Chapter:
    index: int
    title: str
    chunk_ids: list[str] = field(default_factory=list)


@dataclass
class Book:
    id: str
    title: str
    format: str
    chapters: list[Chapter] = field(default_factory=list)
    chunks: dict[str, Chunk] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "id": self.id, "title": self.title, "format": self.format,
            "chapters": [asdict(c) for c in self.chapters],
            "chunks": {k: asdict(v) for k, v in self.chunks.items()},
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Book":
        b = cls(id=d["id"], title=d["title"], format=d["format"])
        b.chapters = [Chapter(**c) for c in d.get("chapters", [])]
        b.chunks = {k: Chunk(**v) for k, v in d.get("chunks", {}).items()}
        return b

    def toc(self) -> str:
        lines = []
        for ch in self.chapters:
            n = sum(estimate_tokens(self.chunks[cid].text) for cid in ch.chunk_ids if cid in self.chunks)
            lines.append(f"第{ch.index}章 {ch.title}（约{n}token，{len(ch.chunk_ids)}片段）")
        return "\n".join(lines)


class UnsupportedBookError(Exception):
    pass


def _split_text_chunks(text: str, target: int = CHUNK_TARGET_TOKENS) -> list[str]:
    """按段落聚合到目标 token；超长段落硬切。"""
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    chunks: list[str] = []
    buf: list[str] = []
    buf_tokens = 0
    for p in paras:
        pt = estimate_tokens(p)
        if pt > target * 1.5:
            if buf:
                chunks.append("\n\n".join(buf))
                buf, buf_tokens = [], 0
            # 硬切长段：按 token 密度折算字符步长（CJK≈1字/token，ASCII≈4字符/token），
            # 避免纯中文长段被切成 ~2倍目标的超大块
            density = pt / max(1, len(p))  # token/字符
            step = max(200, int(target / max(density, 0.25)))
            for i in range(0, len(p), step):
                chunks.append(p[i:i + step])
            continue
        if buf_tokens + pt > target and buf:
            chunks.append("\n\n".join(buf))
            buf, buf_tokens = [], 0
        buf.append(p)
        buf_tokens += pt
    if buf:
        chunks.append("\n\n".join(buf))
    return chunks or ([text.strip()] if text.strip() else [])


def _add_chapter(book: Book, title: str, text: str, page: int | None = None,
                 images: list[str] | None = None) -> None:
    idx = len(book.chapters) + 1
    ch = Chapter(index=idx, title=title or f"第{idx}节")
    pieces = _split_text_chunks(text)
    for i, piece in enumerate(pieces):
        cid = f"c{idx}-{i + 1}"
        chunk = Chunk(id=cid, chapter=idx, index=i + 1, text=piece, page=page,
                      images=(images or []) if i == 0 else [])
        book.chunks[cid] = chunk
        ch.chunk_ids.append(cid)
    if not pieces and images:
        cid = f"c{idx}-1"
        book.chunks[cid] = Chunk(id=cid, chapter=idx, index=1, text="", page=page, images=images)
        ch.chunk_ids.append(cid)
    book.chapters.append(ch)


def parse_txt_md(data: bytes, filename: str) -> tuple[Book, dict[str, bytes]]:
    text = data.decode("utf-8", "replace")
    fmt = "md" if filename.lower().endswith((".md", ".markdown")) else "txt"
    book = Book(id=uuid.uuid4().hex[:12], title=Path(filename).stem, format=fmt)
    # Markdown 按标题分章；txt 按空行大分隔或整体
    if fmt == "md":
        parts = re.split(r"(?m)^(#{1,2})\s+(.+)$", text)
        if len(parts) >= 3:
            preface = parts[0].strip()
            if preface:
                _add_chapter(book, "前言", preface)
            pending_title: str | None = None
            for i in range(1, len(parts) - 1, 3):
                title = parts[i + 1].strip()
                body = parts[i + 2].strip()
                if not body:
                    # 空体标题（如 # 后紧跟 ##）：不生成零片段章节，
                    # 记为待合并标题，并入下一个有内容的章，避免 toc/建图计数虚增。
                    pending_title = f"{pending_title} / {title}" if pending_title else title
                    continue
                if pending_title:
                    title = f"{pending_title} / {title}"
                    pending_title = None
                _add_chapter(book, title, body)
            if pending_title:
                # 全书末尾的空标题：挂到最后一章标题上，不单独成章
                if book.chapters:
                    book.chapters[-1].title += f" / {pending_title}"
                else:
                    _add_chapter(book, pending_title, "")
        else:
            _add_chapter(book, book.title, text)
    else:
        _add_chapter(book, book.title, text)
    return book, {}


def parse_pdf(data: bytes, filename: str, asset_dir: Path) -> tuple[Book, dict[str, bytes]]:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception as e:
            raise UnsupportedBookError("加密 PDF 无法解析") from e
    meta_title = None
    try:
        if reader.metadata and reader.metadata.title:
            meta_title = str(reader.metadata.title)
    except Exception:
        pass
    book = Book(id=uuid.uuid4().hex[:12], title=meta_title or Path(filename).stem, format="pdf")
    assets: dict[str, bytes] = {}
    # 每页文本聚合，按 ~4 页一章避免章节过碎；同时提取图片
    pages_text: list[tuple[int, str, list[str]]] = []
    total_chars = 0
    for pno, page in enumerate(reader.pages, start=1):
        try:
            txt = page.extract_text() or ""
        except Exception:
            txt = ""
        total_chars += len(txt.strip())
        imgs: list[str] = []
        # 逐张提取：pypdf 的 page.images 惰性求值，单张失败（如无 pillow、坏图）
        # 不应中断整页/整书；无 pillow 时 ImportError 只发生一次即停止尝试
        try:
            image_list = page.images
            for i in range(len(image_list)):
                try:
                    img = image_list[i]
                except ImportError:
                    break
                except Exception:
                    continue
                suffix = Path(img.name).suffix or ".png"
                name = f"{book.id}-p{pno}-{len(assets) + 1}{suffix}"
                assets[name] = img.data
                imgs.append(name)
        except Exception:
            pass
        pages_text.append((pno, txt, imgs))
    if total_chars < 50 and not assets:
        raise UnsupportedBookError("PDF 无可提取文本（可能为扫描件），demo 不支持 OCR")
    group = 4
    for start in range(0, len(pages_text), group):
        grp = pages_text[start:start + group]
        text = "\n\n".join(t for _, t, _ in grp if t.strip())
        imgs = [n for _, _, ii in grp for n in ii]
        first_page = grp[0][0]
        _add_chapter(book, f"第{first_page}-{grp[-1][0]}页", text, page=first_page, images=imgs)
    return book, assets


def parse_epub(data: bytes, filename: str, asset_dir: Path) -> tuple[Book, dict[str, bytes]]:
    import posixpath
    from urllib.parse import unquote, urldefrag

    import ebooklib
    from ebooklib import epub
    from bs4 import BeautifulSoup

    book_src = epub.read_epub(io.BytesIO(data))
    titles = book_src.get_metadata("DC", "title")
    title = titles[0][0] if titles else Path(filename).stem
    book = Book(id=uuid.uuid4().hex[:12], title=title, format="epub")
    assets: dict[str, bytes] = {}
    for item in book_src.get_items_of_type(ebooklib.ITEM_DOCUMENT):
        soup = BeautifulSoup(item.get_content(), "lxml")
        for tag in soup(["script", "style"]):
            tag.decompose()
        heading = soup.find(["h1", "h2", "title"])
        ch_title = heading.get_text(strip=True) if heading else Path(item.get_name()).stem
        imgs: list[str] = []
        seen_refs: set[str] = set()
        for img_tag in soup.find_all("img"):
            src = img_tag.get("src", "") or ""
            if not src or src.startswith(("http://", "https://", "data:")):
                continue
            # src 是相对当前文档项的路径（可能含 ../ 与 URL 编码/锚点），需规范化后查找
            href = unquote(urldefrag(src)[0])
            base = posixpath.dirname(item.get_name())
            resolved = posixpath.normpath(posixpath.join(base, href)) if base else posixpath.normpath(href)
            ref = (book_src.get_item_with_href(resolved)
                   or book_src.get_item_with_href(href)
                   or book_src.get_item_with_href(posixpath.basename(href)))
            if ref is None or ref.get_name() in seen_refs:
                continue
            seen_refs.add(ref.get_name())
            name = f"{book.id}-{len(assets) + 1}{Path(ref.get_name()).suffix or '.png'}"
            assets[name] = ref.get_content()
            imgs.append(name)
        text = soup.get_text("\n", strip=True)
        if text.strip() or imgs:
            _add_chapter(book, ch_title, text, images=imgs)
    if not book.chapters:
        raise UnsupportedBookError("EPUB 无可读文档内容")
    return book, assets


def parse_book(data: bytes, filename: str, asset_dir: Path) -> tuple[Book, dict[str, bytes]]:
    ext = Path(filename).suffix.lower()
    asset_dir.mkdir(parents=True, exist_ok=True)
    if ext in (".txt", ".md", ".markdown"):
        book, assets = parse_txt_md(data, filename)
    elif ext == ".pdf":
        book, assets = parse_pdf(data, filename, asset_dir)
    elif ext == ".epub":
        book, assets = parse_epub(data, filename, asset_dir)
    else:
        raise UnsupportedBookError(f"不支持的格式: {ext}（支持 txt/md/pdf/epub）")
    for name, blob in assets.items():
        (asset_dir / name).write_bytes(blob)
    return book, assets