"""文档正文抽取：PDF / Word / Excel / PowerPoint / 纯文本。

缺少可选依赖时返回 None 并记录原因，由调用方标记为「未索引正文」，
不会因为单个文档解析失败影响入库流程。
"""
from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger(__name__)

# 单份文档最多抽取的字符数，避免超大文件拖垮检索与内存
MAX_CHARS = 2_000_000

PLAIN_SUFFIXES = {".txt", ".md", ".text", ".csv", ".json", ".log"}
PDF_SUFFIXES = {".pdf"}
WORD_SUFFIXES = {".docx"}
EXCEL_SUFFIXES = {".xlsx", ".xlsm"}
SLIDE_SUFFIXES = {".pptx"}
SUPPORTED_SUFFIXES = PLAIN_SUFFIXES | PDF_SUFFIXES | WORD_SUFFIXES | EXCEL_SUFFIXES | SLIDE_SUFFIXES


def _truncate(text: str) -> str:
    text = text.strip()
    if len(text) > MAX_CHARS:
        return text[:MAX_CHARS] + "\n[内容过长，已截断]"
    return text


def _read_plain(path: Path) -> str:
    for encoding in ("utf-8", "gbk", "utf-16"):
        try:
            return path.read_text(encoding=encoding)
        except UnicodeDecodeError:
            continue
        except OSError as exc:
            raise RuntimeError(f"读取失败：{exc}") from exc
    return path.read_text(encoding="utf-8", errors="ignore")


def _read_pdf(path: Path) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise RuntimeError("未安装 pypdf，无法解析 PDF") from exc
    reader = PdfReader(str(path))
    pages = []
    for i, page in enumerate(reader.pages):
        try:
            pages.append(page.extract_text() or "")
        except Exception as exc:  # 单页解析失败不影响整份文档
            log.warning("PDF 第 %d 页解析失败（%s）：%s", i + 1, path.name, exc)
    return "\n".join(pages)


def _read_docx(path: Path) -> str:
    try:
        import docx
    except ImportError as exc:
        raise RuntimeError("未安装 python-docx，无法解析 Word 文档") from exc
    document = docx.Document(str(path))
    parts = [p.text for p in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            if any(cells):
                parts.append("\t".join(cells))
    return "\n".join(parts)


def _read_xlsx(path: Path) -> str:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise RuntimeError("未安装 openpyxl，无法解析 Excel 文档") from exc
    wb = load_workbook(str(path), read_only=True, data_only=True)
    parts = []
    try:
        for ws in wb.worksheets:
            parts.append(f"# {ws.title}")
            for row in ws.iter_rows(values_only=True):
                cells = ["" if c is None else str(c) for c in row]
                if any(c.strip() for c in cells):
                    parts.append("\t".join(cells))
    finally:
        wb.close()
    return "\n".join(parts)


def _read_pptx(path: Path) -> str:
    try:
        from pptx import Presentation
    except ImportError as exc:
        raise RuntimeError("未安装 python-pptx，无法解析 PPT") from exc
    prs = Presentation(str(path))
    parts = []
    for i, slide in enumerate(prs.slides, 1):
        parts.append(f"# 第 {i} 页")
        for shape in slide.shapes:
            text = getattr(shape, "text", "")
            if text and text.strip():
                parts.append(text.strip())
    return "\n".join(parts)


def extract_text(path: str | Path) -> str | None:
    """抽取文档正文。成功返回文本（可能为空串），不支持或失败返回 None。"""
    p = Path(path)
    suffix = p.suffix.lower()
    try:
        if suffix in PLAIN_SUFFIXES:
            text = _read_plain(p)
        elif suffix in PDF_SUFFIXES:
            text = _read_pdf(p)
        elif suffix in WORD_SUFFIXES:
            text = _read_docx(p)
        elif suffix in EXCEL_SUFFIXES:
            text = _read_xlsx(p)
        elif suffix in SLIDE_SUFFIXES:
            text = _read_pptx(p)
        else:
            return None
    except Exception as exc:
        log.warning("抽取正文失败（%s）：%s", p.name, exc)
        return None
    return _truncate(text)


def supports(path: str | Path) -> bool:
    return Path(path).suffix.lower() in SUPPORTED_SUFFIXES
