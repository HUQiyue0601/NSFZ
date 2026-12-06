"""书籍解析入库：EPUB / PDF / TXT / Markdown → 章节 → 片段（含插图资产）。"""
from __future__ import annotations

import base64
import io
import re
import uuid
import zipfile
from dataclasses import dataclass, field, asdict
from pathlib import Path
from xml.etree import ElementTree as ET

from .tokens import estimate_tokens

CHUNK_TARGET_TOKENS = 800

#: 目录里章节短标题的最大长度（PDF 没有真章名，只能取章首行充当）。
_TOC_HEADING_MAX = 24
#: 超过这个长度的候选行基本是正文（英文正文行宽约 60–90 字符），不拿来当标题。
_HEADING_SOURCE_MAX = 48
#: 节号开头的行（"1.1 Introduction" / "3.2.1 Damping"）几乎一定是真标题。
_SECTION_NO_RE = re.compile(r"^\d+(?:\.\d+)+\s+\S")
#: 图表/例题的题注不是章节标题（实测 *Waves* 里 `Figure 1.2 …`、`Example 5 …` 会混入）。
_NOISE_PREFIX_RE = re.compile(r"^(?:figure|table|example|problem|exercise|fig\.|tab\.)\b", re.I)
#: PDF 按页聚合出的占位章名，形如 "第13-16页"。
_PAGE_RANGE_RE = re.compile(r"^第\d+-\d+页$")


#: 判定"索引/参考文献式章节"的阈值。实测 Waves（164 章）只有末尾 3 章命中：
#: 页号结尾 75–87%、短行 54–59%、行数 313–408；正文各章页号结尾中位数 17%、最高
#: 58%，行数多在 100–160。最接近的未命中章（193 行 / 50% 页号）离阈值仍有余量。
_INDEX_MIN_LINES = 200
_INDEX_PAGE_END_RATIO = 0.60
_INDEX_SHORT_LINE_RATIO = 0.45
_INDEX_SHORT_LINE = 30
_PAGE_END_RE = re.compile(r"\d{1,4}(?:\s*[–-]\s*\d{1,4})?\s*[.)]?\s*$")


def looks_like_index_section(text: str) -> bool:
    """判断一章是不是索引/参考文献这类"条目页"，而不是可讲解的正文。

    这类页面每一行都是「词条, 页码」，模型会试图把**每个词条**都抽成知识点，输出
    瞬间爆掉：实测 Waves 的 INDEX 章抽出 183 个节点、参考文献章 151 个，另一章
    直接超过 48000 token 被截断。它们对教学没有价值，建图时应跳过；阅读与目录不受影响。

    判据只看结构（不调模型、不看语言）：行数够多 + 绝大多数行以页码结束 + 行普遍很短。
    """
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) < _INDEX_MIN_LINES:
        return False
    page_end = sum(1 for ln in lines if _PAGE_END_RE.search(ln)) / len(lines)
    if page_end < _INDEX_PAGE_END_RATIO:
        return False
    short = sum(1 for ln in lines if len(ln) < _INDEX_SHORT_LINE) / len(lines)
    return short >= _INDEX_SHORT_LINE_RATIO


def _candidate_lines(text: str, limit: int = 5) -> list[str]:
    """取章节开头的若干"可能像标题"的行。

    跳过空行、纯数字（页码）、单字符行（装饰符/项目符号），去掉行尾标点。
    不截断 —— 样板行判定要在完整行上做。
    """
    out: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if len(line) < 2 or line.isdigit():
            continue
        out.append(line.rstrip(" .·。;；,，:：-—"))
        if len(out) >= limit:
            break
    return out


def _norm_line(line: str) -> str:
    """归一化后再比样板行：忽略大小写、空白、标点与数字差异。"""
    return re.sub(r"[\W\d_]+", "", line).lower()


def _trim_heading(line: str) -> str:
    line = line.strip()
    if len(line) <= _TOC_HEADING_MAX:
        return line
    return line[:_TOC_HEADING_MAX - 1].rstrip() + "…"


def _looks_like_heading(line: str) -> bool:
    """粗判一行是否像标题。

    实测（*Waves*）混进来的是公式残片、正文断句与图表题注：
    `(a11 − ω2)x + a12y = 0,`、`2ψa = A1 cos(ω1t + φ1)`、`Mψ`、`Thus`、`Figure 1.2 …`。
    标题的通性相反：不含运算符、不以逗号分号结尾、字母/汉字占多数。

    ⚠️ 中英文要分开判：`1.1 引言`、`简谐振动` 这类中文短标题按"词数≥2"会被全部
    误杀（中文不靠空格分词），所以节号开头直接放行、中文改用行长上限。
    """
    if not 4 <= len(line) <= _HEADING_SOURCE_MAX:
        return False
    if line[-1] in ",;，；":
        return False
    if re.search(r"[=<>±×÷∑∫√≈≤≥]", line):
        return False
    if _NOISE_PREFIX_RE.match(line):
        return False
    letters = sum(1 for c in line if c.isalpha() or "\u4e00" <= c <= "\u9fff")
    if letters / len(line) < 0.5:
        return False
    if any("\u4e00" <= c <= "\u9fff" for c in line):
        # 中文正文行通常 30–40 字铺满行宽，标题明显更短
        return len(line) <= 24 or bool(_SECTION_NO_RE.match(line))
    if _SECTION_NO_RE.match(line):
        return True
    return len(line.split()) >= 2


def _pick_heading(usable: list[str]) -> str:
    """从候选行里挑一个最像标题的；挑不出就返回空串（回退页范围）。

    判据按可靠性排序：节号开头 > 不是小写开头（小写多为跨页续句）。
    """
    ok = [line for line in usable if _looks_like_heading(line)]
    for line in ok:
        if _SECTION_NO_RE.match(line):
            return line
    for line in ok:
        if not line[:1].islower():
            return line
    return ""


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
    #: 目录里用的短标题。PDF 没有章节元数据，只能从章首行提取；md/epub 的 title
    #: 本身就是真标题，此字段留空，目录回退用 title。**派生字段，不落盘**（见 to_dict）。
    heading: str = ""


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
            # ⚠️ heading 是派生的（由 assign_headings 从正文现算），刻意不落盘：
            # 落盘会让旧版代码的 `Chapter(**c)` 因未知字段直接 TypeError，
            # 而 SessionManager.init() 没有容错 —— 回滚一次 fz 就起不来。
            "chapters": [{"index": c.index, "title": c.title, "chunk_ids": c.chunk_ids}
                         for c in self.chapters],
            "chunks": {k: asdict(v) for k, v in self.chunks.items()},
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Book":
        b = cls(id=d["id"], title=d["title"], format=d["format"])
        b.chapters = [Chapter(**c) for c in d.get("chapters", [])]
        b.chunks = {k: Chunk(**v) for k, v in d.get("chunks", {}).items()}
        b.assign_headings()
        return b

    def chapter_text(self, ch: "Chapter") -> str:
        return "\n".join(self.chunks[c].text for c in ch.chunk_ids if c in self.chunks)

    def assign_headings(self) -> None:
        """给"页范围章名"的章节补目录短标题。

        两遍：先统计候选首行在**各章之间**的出现次数，判为页眉/页脚样板行的丢弃；
        再给每章挑第一条非样板行。挑不出就留空，目录回退页范围。

        样板行的两条判据（缺一不可）：
        - 出现在超过 1/4 的章节里；
        - 或出现在**全部**章节里（书只有两三章时，页眉也可能在每章各出现一次）。

        之所以不能"取首行"了事：实测 *Waves* 里 164 章有 100+ 章的首行都是页眉
        `BERKELEY PHYSICS COURSE`，那样目录会变成上百行相同文字，比页范围更糟。
        """
        targets = [ch for ch in self.chapters
                   if not ch.heading and _PAGE_RANGE_RE.match(ch.title or "")]
        # 单章没有"跨章样板"可言，取出来的首行多半是页眉或正文，保留页范围更诚实
        if len(targets) < 2:
            return
        candidates: dict[int, list[str]] = {}
        freq: dict[str, int] = {}
        for ch in targets:
            lines = _candidate_lines(self.chapter_text(ch))
            candidates[ch.index] = lines
            for line in lines:
                key = _norm_line(line)
                if key:
                    freq[key] = freq.get(key, 0) + 1
        boiler_limit = max(2, len(targets) // 4)

        def is_boiler(key: str) -> bool:
            n = freq.get(key, 0)
            return n > 1 and (n > boiler_limit or n >= len(targets))

        picked: dict[int, str] = {}
        for ch in targets:
            usable = [line for line in candidates[ch.index]
                      if not is_boiler(_norm_line(line))]
            picked[ch.index] = _pick_heading(usable)
        # 按**完整**标题去重（截断后的相同前缀不算重名），重名的退回页范围
        counts: dict[str, int] = {}
        for text in picked.values():
            if text:
                counts[text] = counts.get(text, 0) + 1
        for ch in targets:
            text = picked[ch.index]
            ch.heading = _trim_heading(text) if text and counts.get(text) == 1 else ""

    def toc(self) -> str:
        """目录：每章一行，只保留「序号 + 短标签」。

        不再输出每章的 token 数与片段数 —— 那是给人看的元数据，模型用不上，却要
        为每个 agent step 重新支付一次（164 章的书，带元数据约 3000 token/步）。
        """
        return "\n".join(f"第{ch.index}章 {ch.heading or ch.title}" for ch in self.chapters)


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
    # 章名是页范围（人看的位置），另从章首行提取短标题供目录使用（模型看的导航）
    book.assign_headings()
    return book, assets


def parse_epub(data: bytes, filename: str, asset_dir: Path) -> tuple[Book, dict[str, bytes]]:
    """解析常见 reflowable EPUB（EPUB 2/3），不依赖 AGPL 的 ebooklib。

    只做 demo 需要的事：container.xml → OPF → 按 spine 顺序取 XHTML，
    提取标题、正文和引用到的插图。DRM、固定版式和复杂导航不在支持范围内。
    """
    import posixpath
    import warnings
    from urllib.parse import unquote, urldefrag

    from bs4 import BeautifulSoup, XMLParsedAsHTMLWarning

    def local_name(tag: object) -> str:
        return str(tag).rsplit("}", 1)[-1]

    def read_xml(blob: bytes, label: str) -> ET.Element:
        try:
            return ET.fromstring(blob)
        except ET.ParseError as exc:
            raise UnsupportedBookError(f"EPUB 的 {label} 不是有效 XML: {exc}") from exc

    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise UnsupportedBookError(f"EPUB 不是有效的 ZIP 文件: {exc}") from exc

    with archive:
        names = set(archive.namelist())
        if "META-INF/container.xml" not in names:
            raise UnsupportedBookError("EPUB 缺少 META-INF/container.xml")
        container = read_xml(archive.read("META-INF/container.xml"), "container.xml")
        rootfile = next(
            (node for node in container.iter()
             if local_name(node.tag) == "rootfile" and node.get("full-path")),
            None,
        )
        if rootfile is None:
            raise UnsupportedBookError("EPUB 的 container.xml 没有 rootfile")
        opf_path = posixpath.normpath(unquote(rootfile.get("full-path", "")))
        try:
            opf_blob = archive.read(opf_path)
        except KeyError as exc:
            raise UnsupportedBookError(f"EPUB 找不到 OPF：{opf_path}") from exc
        opf = read_xml(opf_blob, "OPF")
        opf_dir = posixpath.dirname(opf_path)

        title = Path(filename).stem
        metadata = next((node for node in opf.iter() if local_name(node.tag) == "metadata"), None)
        if metadata is not None:
            for node in metadata:
                if local_name(node.tag) == "title" and (node.text or "").strip():
                    title = node.text.strip()
                    break

        manifest_by_id: dict[str, dict[str, str]] = {}
        manifest_by_path: dict[str, dict[str, str]] = {}
        manifest = next((node for node in opf.iter() if local_name(node.tag) == "manifest"), None)
        for node in (manifest if manifest is not None else []):
            if local_name(node.tag) != "item":
                continue
            item_id = node.get("id")
            href = node.get("href")
            if not item_id or not href or href.startswith(("http://", "https://", "data:")):
                continue
            rel = posixpath.normpath(unquote(urldefrag(href)[0]))
            record = {
                "href": rel,
                "media": (node.get("media-type") or "").lower(),
                "properties": (node.get("properties") or "").lower(),
                "zip": posixpath.normpath(posixpath.join(opf_dir, rel)),
            }
            manifest_by_id[item_id] = record
            manifest_by_path[rel] = record

        spine = next((node for node in opf.iter() if local_name(node.tag) == "spine"), None)
        documents: list[dict[str, str]] = []
        for node in (spine if spine is not None else []):
            if local_name(node.tag) != "itemref":
                continue
            if (node.get("linear") or "yes").lower() == "no":
                continue
            record = manifest_by_id.get(node.get("idref") or "")
            if record is not None:
                documents.append(record)
        if not documents:
            documents = [
                record for record in manifest_by_id.values()
                if record["media"] in ("application/xhtml+xml", "text/html")
            ]

        toc_labels: dict[str, str] = {}

        def add_toc_label(base_zip: str, href: str, label: str) -> None:
            if not href or not label.strip():
                return
            target = posixpath.normpath(
                posixpath.join(posixpath.dirname(base_zip), unquote(urldefrag(href)[0]))
            )
            toc_labels[target] = " ".join(label.split())

        # EPUB 2：NCX 目录。书名页/章节页往往只有 <title>书名</title>，没有 h1，
        # 真实章名只在 NCX 的 navLabel 里，所以这里必须把目录读出来。
        for record in manifest_by_id.values():
            if record["media"] != "application/x-dtbncx+xml":
                continue
            try:
                ncx = ET.fromstring(archive.read(record["zip"]))
            except (KeyError, ET.ParseError):
                continue
            for nav_point in ncx.iter():
                if local_name(nav_point.tag) != "navPoint":
                    continue
                label = next(
                    (child for child in nav_point if local_name(child.tag) == "navLabel"),
                    None,
                )
                text = next(
                    (child for child in label if local_name(child.tag) == "text"),
                    None,
                ) if label is not None else None
                content = next(
                    (child for child in nav_point if local_name(child.tag) == "content"),
                    None,
                )
                if text is not None and content is not None:
                    add_toc_label(record["zip"], content.get("src", ""), text.text or "")

        # EPUB 3：nav 文档里的 <nav epub:type="toc">。
        for record in manifest_by_id.values():
            if "nav" not in record["properties"].split():
                continue
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", XMLParsedAsHTMLWarning)
                    nav_soup = BeautifulSoup(archive.read(record["zip"]), "lxml")
            except KeyError:
                continue
            for nav in nav_soup.find_all("nav"):
                if "toc" not in (nav.get("epub:type") or nav.get("type") or ""):
                    continue
                for anchor in nav.find_all("a"):
                    add_toc_label(
                        record["zip"],
                        anchor.get("href", ""),
                        anchor.get_text(" ", strip=True),
                    )

        book = Book(id=uuid.uuid4().hex[:12], title=title, format="epub")
        assets: dict[str, bytes] = {}
        for document in documents:
            if document["media"] not in ("application/xhtml+xml", "text/html"):
                continue
            try:
                raw = archive.read(document["zip"])
            except KeyError:
                continue
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", XMLParsedAsHTMLWarning)
                soup = BeautifulSoup(raw, "lxml")
            for tag in soup(["script", "style"]):
                tag.decompose()
            heading = soup.find(["h1", "h2"])
            heading_text = heading.get_text(strip=True) if heading else ""
            title_tag = soup.find("title")
            title_text = title_tag.get_text(strip=True) if title_tag else ""
            toc_title = toc_labels.get(document["zip"], "")
            if heading_text and heading_text != book.title:
                chapter_title = heading_text
            elif toc_title:
                chapter_title = toc_title
            elif title_text and title_text != book.title:
                chapter_title = title_text
            else:
                chapter_title = Path(document["href"]).stem
            images: list[str] = []
            seen: set[str] = set()
            for img_tag in soup.find_all("img"):
                src = img_tag.get("src", "") or ""
                if not src or src.startswith(("http://", "https://", "data:")):
                    continue
                href = unquote(urldefrag(src)[0])
                resolved = posixpath.normpath(
                    posixpath.join(posixpath.dirname(document["href"]), href)
                )
                ref = manifest_by_path.get(resolved) or manifest_by_path.get(
                    posixpath.basename(resolved)
                )
                if ref is None or ref["href"] in seen:
                    continue
                seen.add(ref["href"])
                try:
                    blob = archive.read(ref["zip"])
                except KeyError:
                    continue
                suffix = posixpath.splitext(ref["href"])[1] or ".png"
                name = f"{book.id}-{len(assets) + 1}{suffix}"
                assets[name] = blob
                images.append(name)
            text = soup.get_text("\n", strip=True)
            if text.strip() or images:
                _add_chapter(book, chapter_title, text, images=images)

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