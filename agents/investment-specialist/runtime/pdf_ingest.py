"""SHA-256 去重、pdfplumber 表格提取、pypdfium2 + bookscan OCR 降级。

阶段一（零 Token 确定性预处理，SPEC v0.10 §6.1）：

1. 计算原始字节/公告载荷 SHA-256，``doc_id = 'doc_' + sha256[:24]``；
   重复投递零 Token 跳过并直接归档；
2. 优先 ``pdfplumber`` 逐页提取文本与财务预测表格（跨页三表转紧凑
   Markdown Table）；
3. 前 3 页平均每页有效非空白字符数 < 80 判定为扫描件：``pypdfium2`` 按
   200 DPI 光栅化为 numpy 图像矩阵，复用 ``bookscan`` 的本地 / RemoteOCR
   管线识别（彻底规避 PyMuPDF/Ghostscript 的 AGPL 依赖）；
4. 产物写 ``pending/<doc_id>.md``，登记 ``ingest_status='pending'``。

全部重型依赖均为运行期动态导入：核心离线单测对本模块零第三方硬依赖
（提取器 / OCR / 网络抓取均可注入替身）。
"""

from __future__ import annotations

import hashlib
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Sequence

SCANNED_CHAR_THRESHOLD = 80
SCANNED_PROBE_PAGES = 3
OCR_DPI = 200

FINANCE_TABLE_KEYWORDS = ("盈利预测", "资产负债", "毛利率", "EPS", "归母净利润")

DOC_ID_PREFIX = "doc_"


class IngestError(ValueError):
    """Raised when a document cannot be ingested deterministically."""


@dataclass
class PageExtraction:
    page: int
    text: str = ""
    tables_md: list[str] = field(default_factory=list)
    ocr: bool = False


@dataclass
class Extraction:
    doc_id: str
    title: str
    pages: list[PageExtraction] = field(default_factory=list)
    ocr_used: bool = False
    error: str | None = None

    @property
    def char_counts(self) -> list[int]:
        return [len("".join(page.text.split())) for page in self.pages]

    def looks_scanned(self) -> bool:
        probe = self.char_counts[:SCANNED_PROBE_PAGES]
        if not probe:
            return True
        return (sum(probe) / len(probe)) < SCANNED_CHAR_THRESHOLD


# ---------------------------------------------------------------------------
# 哈希与 doc_id
# ---------------------------------------------------------------------------

def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def doc_id_for(payload_hash: str) -> str:
    return f"{DOC_ID_PREFIX}{payload_hash[:24]}"


def payload_doc_id(payload: str) -> str:
    """doc_id for remote payloads (URL + title + body) without local files."""
    return doc_id_for(sha256_bytes(payload.encode("utf-8")))


# ---------------------------------------------------------------------------
# 归档
# ---------------------------------------------------------------------------

def archive_relative_path(state_dir: Path, filename: str, *, when: datetime | None = None) -> Path:
    stamp = when or datetime.now()
    return Path("archive") / f"{stamp:%Y}" / f"{stamp:%m}" / filename


def move_to_archive(state_dir: Path, source: Path, *, when: datetime | None = None) -> str:
    """Move a file into archive/YYYY/MM/ and return its state-relative path."""
    state_dir = Path(state_dir)
    relative = archive_relative_path(state_dir, source.name, when=when)
    dest = state_dir / relative
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        stem, suffix = dest.stem, dest.suffix
        counter = 1
        while dest.exists():
            dest = dest.with_name(f"{stem}-{counter}{suffix}")
            counter += 1
        relative = relative.with_name(dest.name)
    shutil.move(str(source), str(dest))
    return str(relative)


# ---------------------------------------------------------------------------
# Markdown 组装
# ---------------------------------------------------------------------------

def table_to_markdown(table: Sequence[Sequence[Any]]) -> str:
    rows = [[("" if cell is None else str(cell).replace("\n", " ").strip())
             for cell in row] for row in table]
    if not rows:
        return ""
    width = max(len(row) for row in rows)
    rows = [row + [""] * (width - len(row)) for row in rows]
    lines = ["| " + " | ".join(rows[0]) + " |",
             "| " + " | ".join(["---"] * width) + " |"]
    lines.extend("| " + " | ".join(row) + " |" for row in rows[1:])
    return "\n".join(lines)


def build_markdown(extraction: Extraction, *, source_channel: str,
                   source_url: str | None = None, institution: str | None = None,
                   published_at: str | None = None) -> str:
    header = [
        f"# {extraction.title}",
        "",
        f"- doc_id: {extraction.doc_id}",
        f"- source_channel: {source_channel}",
        f"- ocr_used: {int(extraction.ocr_used)}",
    ]
    if institution:
        header.append(f"- institution: {institution}")
    if source_url:
        header.append(f"- source_url: {source_url}")
    if published_at:
        header.append(f"- published_at: {published_at}")
    parts = ["\n".join(header), ""]
    for page in extraction.pages:
        parts.append(f"<!-- page {page.page} -->")
        if page.text.strip():
            parts.append(page.text.strip())
        for table_md in page.tables_md:
            if table_md.strip():
                parts.append("")
                parts.append(table_md)
        parts.append("")
    if extraction.error:
        parts.append(f"> extraction error: {extraction.error}")
    return "\n".join(parts)


def write_pending(state_dir: Path, doc_id: str, markdown: str) -> str:
    pending_dir = Path(state_dir) / "pending"
    pending_dir.mkdir(parents=True, exist_ok=True)
    path = pending_dir / f"{doc_id}.md"
    path.write_text(markdown, encoding="utf-8")
    return str(Path("pending") / path.name)


# ---------------------------------------------------------------------------
# PDF 提取（原生 → OCR 降级）
# ---------------------------------------------------------------------------

def _extract_native_pdfplumber(path: Path) -> tuple[list[PageExtraction], str | None]:
    import pdfplumber  # type: ignore

    pages: list[PageExtraction] = []
    error = None
    with pdfplumber.open(path) as pdf:
        for number, page in enumerate(pdf.pages, start=1):
            text = page.extract_text() or ""
            tables: list[str] = []
            try:
                for table in page.extract_tables():
                    markdown = table_to_markdown(table)
                    if markdown and (
                        any(keyword in markdown for keyword in FINANCE_TABLE_KEYWORDS)
                        or any(keyword in text for keyword in FINANCE_TABLE_KEYWORDS)
                    ):
                        tables.append(markdown)
            except Exception as exc:  # 单页表格解析失败不毁掉整个文档
                error = f"page {number} table extraction failed: {exc}"
            pages.append(PageExtraction(page=number, text=text, tables_md=tables))
    return pages, error


def _extract_native_pypdf(path: Path) -> tuple[list[PageExtraction], str | None]:
    from pypdf import PdfReader  # type: ignore

    reader = PdfReader(str(path))
    pages = [
        PageExtraction(page=number, text=page.extract_text() or "")
        for number, page in enumerate(reader.pages, start=1)
    ]
    return pages, None


def render_page_images(path: Path, dpi: int = OCR_DPI) -> list[Any]:
    """pypdfium2: 将每页渲染为 numpy RGB 图像矩阵（Apache-2.0/BSD，无 AGPL）。"""
    import numpy  # type: ignore  # noqa: F401
    import pypdfium2 as pdfium  # type: ignore

    images = []
    pdf = pdfium.PdfDocument(str(path))
    try:
        scale = dpi / 72.0
        for page in pdf:
            bitmap = page.render(scale=scale)
            images.append(bitmap.to_numpy())
    finally:
        pdf.close()
    return images


def default_ocr(state_dir: Path) -> Any | None:
    """Build the bookscan OCR (local models or RemoteOCR) from local config.

    ``var/investment-specialist/ocr.yaml`` 复用 bookscan 的配置形状
    （``models.remote_command`` 存在时自动路由到 RemoteOCR）。未配置或
    bookscan 依赖缺失时返回 None。
    """
    config_path = Path(state_dir) / "ocr.yaml"
    if not config_path.is_file():
        return None
    try:
        import yaml

        from bookscan.vision import OCR

        config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        return OCR(config)
    except Exception:
        return None


def ocr_page(ocr: Any, image: Any) -> str:
    """Recognize one rendered page: detect text boxes, then recognize crops."""
    try:
        boxes = ocr.detect(image)
    except Exception:
        boxes = []
    if not boxes:
        text, _ = ocr.recognize(image)
        return text or ""
    lines: list[str] = []
    for box in sorted(boxes, key=lambda item: (item.get("bbox") or [0, 0, 0, 0])[1]):
        bbox = box.get("bbox")
        if not bbox or len(bbox) < 4:
            continue
        x0, y0, x1, y1 = (int(value) for value in bbox[:4])
        crop = image[max(y0, 0):max(y1, y0 + 1), max(x0, 0):max(x1, x0 + 1)]
        text, _ = ocr.recognize(crop)
        if text and text.strip():
            lines.append(text.strip())
    return "\n".join(lines)


def extract_pdf(
    path: Path,
    *,
    doc_id: str | None = None,
    title: str | None = None,
    ocr: Any | None = None,
    ocr_factory: Callable[[], Any | None] | None = None,
    dpi: int = OCR_DPI,
) -> Extraction:
    """Native text extraction with scanned-PDF OCR fallback (§6.1 routing)."""
    path = Path(path)
    digest = sha256_file(path)
    extraction = Extraction(doc_id=doc_id or doc_id_for(digest),
                            title=title or path.stem)
    native: list[PageExtraction] = []
    error: str | None = None
    try:
        native, error = _extract_native_pdfplumber(path)
    except ImportError:
        try:
            native, error = _extract_native_pypdf(path)
        except ImportError:
            error = "no PDF parser available: install the 'invest' extra (pdfplumber/pypdf)"
            native = []
    except Exception as exc:
        error = f"native extraction failed: {exc}"
        native = []
    extraction.pages = native
    extraction.error = error

    if extraction.looks_scanned():
        builder = ocr_factory if ocr_factory is not None else (lambda: ocr)
        engine = builder() if builder is not None else None
        if engine is None:
            extraction.error = (extraction.error or "") + (
                "; scanned PDF but no OCR engine configured "
                "(set var/investment-specialist/ocr.yaml for bookscan RemoteOCR)"
            ).strip("; ")
            return extraction
        try:
            images = render_page_images(path, dpi=dpi)
        except Exception as exc:
            extraction.error = f"rasterization failed: {exc}"
            return extraction
        ocr_pages: list[PageExtraction] = []
        for number, image in enumerate(images, start=1):
            text = ocr_page(engine, image)
            ocr_pages.append(PageExtraction(page=number, text=text, ocr=True))
        extraction.pages = ocr_pages
        extraction.ocr_used = True
        if not extraction.error:
            extraction.error = None
    return extraction


# ---------------------------------------------------------------------------
# inbox / feeds / disclosures 摄入
# ---------------------------------------------------------------------------

def _register(
    conn: Any,
    *,
    doc_id: str,
    source_channel: str,
    title: str,
    published_at: str,
    extracted_path: str,
    archive_path: str | None = None,
    source_url: str | None = None,
    institution: str | None = None,
    authors: Sequence[str] = (),
    ocr_used: bool = False,
    canonical_id: str | None = None,
    now: str | None = None,
) -> bool:
    try:
        from .db import insert_source_document
    except ImportError:  # pragma: no cover - script-mode fallback
        from db import insert_source_document  # type: ignore[no-redef]
    return insert_source_document(conn, {
        "doc_id": doc_id,
        "source_channel": source_channel,
        "canonical_id": canonical_id,
        "title": title,
        "institution": institution,
        "authors": list(authors),
        "published_at": published_at,
        "source_url": source_url,
        "archive_path": archive_path,
        "extracted_path": extracted_path,
        "ocr_used": ocr_used,
        "ingest_status": "pending",
    }, now=now)


def scan_inbox(
    conn: Any,
    state_dir: Path,
    *,
    extract: Callable[[Path], Extraction] | None = None,
    ocr: Any | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Retry failed documents in place and archive duplicates of successful ones."""
    try:
        from . import db
    except ImportError:  # standalone script
        import db
    state_dir = Path(state_dir)
    inbox = state_dir / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    (state_dir / "pending").mkdir(parents=True, exist_ok=True)
    summary: dict[str, Any] = {
        "scanned": 0, "new_pending": 0, "skipped_duplicates": 0,
        "failed": 0, "ocr_used": 0, "documents": [],
    }
    extractor = extract or (lambda path: extract_pdf(path, ocr=ocr))
    for pdf_path in sorted(inbox.glob("*.pdf")):
        summary["scanned"] += 1
        digest = sha256_file(pdf_path)
        doc_id = doc_id_for(digest)
        row = conn.execute(
            "SELECT ingest_status FROM source_documents WHERE doc_id = ?", (doc_id,)
        ).fetchone()
        if row is not None and row["ingest_status"] != "failed":
            # 重复投递：零 Token、零新增行，直接归档。
            move_to_archive(state_dir, pdf_path, when=now)
            summary["skipped_duplicates"] += 1
            summary["documents"].append({"doc_id": doc_id, "status": "duplicate"})
            continue
        try:
            extraction = extractor(pdf_path)
        except Exception as exc:
            extraction = Extraction(doc_id, pdf_path.stem, error=f"{type(exc).__name__}: {exc}")
        extraction.doc_id = doc_id
        usable = any(page.text.strip() or any(table.strip() for table in page.tables_md)
                     for page in extraction.pages)
        error = None if usable else (extraction.error or "no extractable PDF content")
        stamp = (now or datetime.now()).astimezone().isoformat(timespec="seconds")
        archive_path = None
        extracted_path = ""
        try:
            with db.transaction(conn):
                # Another scanner may have completed the same digest while
                # this process was extracting a copy with a different name.
                current = db.get_document(conn, doc_id)
                archive_path = move_to_archive(state_dir, pdf_path, when=now)
                if current and current["ingest_status"] != "failed":
                    summary["skipped_duplicates"] += 1
                    summary["documents"].append({"doc_id": doc_id, "status": "duplicate"})
                    continue
                if usable:
                    markdown = build_markdown(extraction, source_channel="pdf_inbox")
                    extracted_path = write_pending(state_dir, doc_id, markdown)
                if not current:
                    _register(conn, doc_id=doc_id, source_channel="pdf_inbox", title=extraction.title,
                              published_at=stamp, extracted_path=extracted_path, archive_path=archive_path,
                              ocr_used=extraction.ocr_used, now=stamp)
                db.update_document(conn, doc_id, ingest_status="failed" if error else "pending",
                                   title=extraction.title or doc_id, ocr_used=int(extraction.ocr_used),
                                   archive_path=archive_path, extracted_path=extracted_path)
                conn.execute(
                    """INSERT INTO pdf_extraction_attempts(doc_id,attempt,archive_path,error,attempted_at)
                       SELECT ?,COALESCE(MAX(attempt),0)+1,?,?,? FROM pdf_extraction_attempts WHERE doc_id=?""",
                    (doc_id, archive_path, error, stamp, doc_id))
        except Exception:
            if archive_path and not pdf_path.exists():
                shutil.move(str(state_dir / archive_path), str(pdf_path))
            if extracted_path:
                (state_dir / extracted_path).unlink(missing_ok=True)
            raise
        if error:
            summary["failed"] += 1
            summary["documents"].append({"doc_id": doc_id, "status": "failed", "error": error,
                                         "archive_path": archive_path})
            continue
        summary["new_pending"] += 1
        if extraction.ocr_used:
            summary["ocr_used"] += 1
        summary["documents"].append({
            "doc_id": doc_id, "status": "pending",
            "title": extraction.title, "ocr_used": extraction.ocr_used,
            "extracted_path": extracted_path,
        })
    summary["pending_total"] = int(conn.execute(
        "SELECT COUNT(*) FROM source_documents WHERE ingest_status = 'pending'"
    ).fetchone()[0])
    return summary


def poll_feeds(
    conn: Any,
    state_dir: Path,
    *,
    feeds: dict[str, Any] | None = None,
    fetch: Callable[[dict[str, Any]], Sequence[dict[str, Any]]] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Poll configured public RSS feeds; SHA-256 dedupe on the entry payload.

    ``fetch`` 注入替身即可离线测试；缺省实现动态导入 ``feedparser``/``httpx``，
    依赖缺失时优雅返回空结果（离线安全）。
    """
    state_dir = Path(state_dir)
    if feeds is None:
        try:
            from .db import load_feeds
        except ImportError:  # pragma: no cover
            from db import load_feeds  # type: ignore[no-redef]
        feeds = load_feeds(state_dir)
    keywords = feeds.get("cninfo_alert_keywords") or {}
    high_priority = [str(kw) for kw in keywords.get("high_priority") or []]
    mute_keywords = [str(kw) for kw in keywords.get("mute_keywords") or []]
    fetcher = fetch or _default_feed_fetch
    stamp = (now or datetime.now()).astimezone().isoformat(timespec="seconds")
    summary: dict[str, Any] = {
        "feeds": 0, "entries": 0, "new_pending": 0, "skipped_duplicates": 0,
        "muted": 0, "errors": [], "documents": [],
    }
    for feed in feeds.get("rss_feeds") or []:
        if not isinstance(feed, dict) or not feed.get("url"):
            continue
        summary["feeds"] += 1
        try:
            entries = fetcher(feed)
        except Exception as exc:
            summary["errors"].append({"feed": feed.get("id"), "error": str(exc)})
            continue
        for entry in entries:
            summary["entries"] += 1
            title = str(entry.get("title") or "").strip()
            link = str(entry.get("link") or "").strip()
            body = str(entry.get("summary") or entry.get("text") or "")
            payload = f"{link}\n{title}\n{body}"
            doc_id = payload_doc_id(payload)
            if conn.execute(
                "SELECT 1 FROM source_documents WHERE doc_id = ?", (doc_id,)
            ).fetchone():
                summary["skipped_duplicates"] += 1
                continue
            if any(kw and kw in title for kw in mute_keywords):
                summary["muted"] += 1
                continue
            priority = "high" if any(kw and kw in title for kw in high_priority) else None
            extraction = Extraction(
                doc_id=doc_id, title=title or link or doc_id,
                pages=[PageExtraction(page=1, text=body)],
            )
            markdown = build_markdown(
                extraction, source_channel="rss_feed", source_url=link or None,
                institution=entry.get("institution"),
                published_at=str(entry.get("published") or stamp),
            )
            extracted_path = write_pending(state_dir, doc_id, markdown)
            _register(
                conn, doc_id=doc_id, source_channel="rss_feed",
                title=extraction.title,
                published_at=str(entry.get("published") or stamp),
                extracted_path=extracted_path, source_url=link or None,
                institution=entry.get("institution"),
                authors=entry.get("authors") or [],
                canonical_id=entry.get("canonical_id"),
            )
            summary["new_pending"] += 1
            summary["documents"].append({
                "doc_id": doc_id, "title": extraction.title,
                "priority": priority, "feed": feed.get("id"),
                "canonical_id": entry.get("canonical_id"),
            })
    summary["pending_total"] = int(conn.execute(
        "SELECT COUNT(*) FROM source_documents WHERE ingest_status = 'pending'"
    ).fetchone()[0])
    return summary


def _default_feed_fetch(feed: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        import feedparser  # type: ignore
    except ImportError:
        return []
    parsed = feedparser.parse(feed["url"])
    entries: list[dict[str, Any]] = []
    for item in parsed.entries:
        entries.append({
            "title": getattr(item, "title", ""),
            "link": getattr(item, "link", ""),
            "summary": getattr(item, "summary", ""),
            "published": getattr(item, "published", ""),
        })
    return entries


def register_disclosures(
    conn: Any,
    state_dir: Path,
    documents: Sequence[Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Register adapter-fetched RawDocuments (cninfo / sec_edgar) with dedupe."""
    stamp = (now or datetime.now()).astimezone().isoformat(timespec="seconds")
    summary = {"new_pending": 0, "skipped_duplicates": 0, "documents": []}
    for document in documents:
        payload = document.payload or f"{document.source_url}\n{document.title}"
        doc_id = payload_doc_id(payload)
        if conn.execute(
            "SELECT 1 FROM source_documents WHERE doc_id = ?", (doc_id,)
        ).fetchone():
            summary["skipped_duplicates"] += 1
            continue
        extraction = Extraction(
            doc_id=doc_id, title=document.title,
            pages=[PageExtraction(page=1, text=document.payload)],
        )
        markdown = build_markdown(
            extraction, source_channel=document.source_channel,
            source_url=document.source_url, institution=document.institution,
            published_at=document.published_at,
        )
        extracted_path = write_pending(state_dir, doc_id, markdown)
        _register(
            conn, doc_id=doc_id, source_channel=document.source_channel,
            title=document.title, published_at=document.published_at or stamp,
            extracted_path=extracted_path, source_url=document.source_url,
            institution=document.institution, authors=document.authors,
            canonical_id=document.canonical_id,
        )
        summary["new_pending"] += 1
        summary["documents"].append({
            "doc_id": doc_id, "title": document.title,
            "canonical_id": document.canonical_id, "priority": document.priority,
        })
    return summary
