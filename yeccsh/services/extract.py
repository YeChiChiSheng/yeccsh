"""文档正文抽取：PDF / Word / Excel / PowerPoint / 纯文本。

缺少可选依赖时返回 None 并记录原因，由调用方标记为「未索引正文」，
不会因为单个文档解析失败影响入库流程。

两道资源防线：
1. 入口按文件大小限流（超大文件直接不索引）；
2. 各格式边抽边按 MAX_CHARS 停止，避免几百 MB 的文档把内存吃光。
"""
from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger(__name__)

# 单份文档最多抽取的字符数
MAX_CHARS = 2_000_000
# 超过这个大小就不做正文索引（读取与解析都可能吃光内存）
MAX_FILE_BYTES = 50 * 1024 * 1024
_TRUNCATED_NOTE = "\n[内容过长，已截断]"

PLAIN_SUFFIXES = {".txt", ".md", ".text", ".csv", ".json", ".log"}
PDF_SUFFIXES = {".pdf"}
WORD_SUFFIXES = {".docx"}
EXCEL_SUFFIXES = {".xlsx", ".xlsm"}
SLIDE_SUFFIXES = {".pptx"}
SUPPORTED_SUFFIXES = PLAIN_SUFFIXES | PDF_SUFFIXES | WORD_SUFFIXES | EXCEL_SUFFIXES | SLIDE_SUFFIXES


def too_large(path: str | Path) -> bool:
    """文件是否大到不该做正文索引。"""
    try:
        return Path(path).stat().st_size > MAX_FILE_BYTES
    except OSError:
        return False


def _truncate(text: str) -> str:
    text = text.strip()
    if len(text) > MAX_CHARS:
        return text[:MAX_CHARS] + _TRUNCATED_NOTE
    return text


def _detect_encoding(raw: bytes) -> str | None:
    """按 BOM 与 NUL 字节分布判断编码；判断不出就返回 None 交给调用方回退。"""
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if raw.startswith(b"\xff\xfe\x00\x00"):
        return "utf-32-le"
    if raw.startswith(b"\x00\x00\xfe\xff"):
        return "utf-32-be"
    if raw.startswith(b"\xff\xfe"):
        return "utf-16-le"
    if raw.startswith(b"\xfe\xff"):
        return "utf-16-be"
    sample = raw[:4096]
    if sample and sample.count(0) > len(sample) * 0.25:
        # 无 BOM 的 UTF-16：ASCII 字符会带大量 NUL，按哪一半更多判断字节序
        even = sample[0::2].count(0)
        odd = sample[1::2].count(0)
        return "utf-16-be" if even > odd else "utf-16-le"
    return None


def _read_plain(path: Path) -> str | None:
    """纯文本：先按大小限流，再按编码探测解码；解不出来就返回 None（宁可不索引也不存乱码）。"""
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise RuntimeError(f"读取失败：{exc}") from exc
    limit_bytes = MAX_CHARS * 4  # UTF-8 一个字符最多 4 字节
    truncated = size > limit_bytes
    try:
        if truncated:
            raw = path.read_bytes()[:limit_bytes]
        else:
            raw = path.read_bytes()
    except OSError as exc:
        raise RuntimeError(f"读取失败：{exc}") from exc

    encoding = _detect_encoding(raw)
    if encoding:
        try:
            text = raw.decode(encoding, "ignore")
            return text + _TRUNCATED_NOTE if truncated else text
        except LookupError:
            pass

    for candidate in ("utf-8", "gbk"):
        try:
            text = raw.decode(candidate)
            return text + _TRUNCATED_NOTE if truncated else text
        except (UnicodeDecodeError, LookupError):
            continue
    log.info("无法识别文本编码，跳过索引：%s", path.name)
    return None


def _read_pdf(path: Path) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise RuntimeError("未安装 pypdf，无法解析 PDF") from exc
    reader = PdfReader(str(path))
    parts: list[str] = []
    total = 0
    for i, page in enumerate(reader.pages):
        try:
            text = page.extract_text() or ""
        except Exception as exc:  # 单页解析失败不影响整份文档
            log.warning("PDF 第 %d 页解析失败（%s）：%s", i + 1, path.name, exc)
            continue
        parts.append(text)
        total += len(text)
        if total >= MAX_CHARS:
            log.info("PDF 内容超过上限，已提前停止抽取：%s", path.name)
            parts.append(_TRUNCATED_NOTE)
            break
    return "\n".join(parts)


def _read_docx(path: Path) -> str:
    try:
        import docx
    except ImportError as exc:
        raise RuntimeError("未安装 python-docx，无法解析 Word 文档") from exc
    document = docx.Document(str(path))
    parts: list[str] = []
    total = 0

    for para in document.paragraphs:
        parts.append(para.text)
        total += len(para.text)
        if total >= MAX_CHARS:
            parts.append(_TRUNCATED_NOTE)
            return "\n".join(parts)

    for table in document.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            if not any(cells):
                continue
            line = "\t".join(cells)
            parts.append(line)
            total += len(line)
            if total >= MAX_CHARS:
                parts.append(_TRUNCATED_NOTE)
                return "\n".join(parts)
    return "\n".join(parts)


def _read_xlsx(path: Path) -> str:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise RuntimeError("未安装 openpyxl，无法解析 Excel 文档") from exc
    wb = load_workbook(str(path), read_only=True, data_only=True)
    parts: list[str] = []
    total = 0
    truncated = False
    try:
        for ws in wb.worksheets:
            parts.append(f"# {ws.title}")
            for row in ws.iter_rows(values_only=True):
                cells = ["" if c is None else str(c) for c in row]
                if not any(c.strip() for c in cells):
                    continue
                line = "\t".join(cells)
                parts.append(line)
                total += len(line)
                if total >= MAX_CHARS:
                    truncated = True
                    break
            if truncated:
                break
    finally:
        wb.close()
    if truncated:
        parts.append(_TRUNCATED_NOTE)
    return "\n".join(parts)


def _read_pptx(path: Path) -> str:
    try:
        from pptx import Presentation
    except ImportError as exc:
        raise RuntimeError("未安装 python-pptx，无法解析 PPT") from exc
    prs = Presentation(str(path))
    parts: list[str] = []
    total = 0
    for i, slide in enumerate(prs.slides, 1):
        parts.append(f"# 第 {i} 页")
        for shape in slide.shapes:
            text = getattr(shape, "text", "")
            if text and text.strip():
                parts.append(text.strip())
                total += len(text)
        if total >= MAX_CHARS:
            parts.append(_TRUNCATED_NOTE)
            break
    return "\n".join(parts)


def extract_text(path: str | Path) -> str | None:
    """抽取文档正文。成功返回文本（可能为空串），不支持或失败返回 None。"""
    p = Path(path)
    if too_large(p):
        log.info("文件超过 %d MB，跳过正文索引：%s", MAX_FILE_BYTES // 1024 // 1024, p.name)
        return None
    suffix = p.suffix.lower()
    try:
        if suffix in PLAIN_SUFFIXES:
            text = _read_plain(p)
            if text is None:
                return None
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
