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


# 常用汉字（判断「这段文字像不像正常中文」用；不追求覆盖全，只做区分度）
_COMMON_CJK = set(
    "的一是了我不人在他有这个上们来到时大地为子中你说生国年着就那和要她出也得里后"
    "自以会家可下而过天去能对小多然于心学么之都好看起发当没成只如事把还用第样道想"
    "作种开美总从无情己面最女但现前些所同日手又行意动方期它头经长儿回位分爱老因很"
    "给名法间斯知世什两次使身者被高已亲其进此话常与活正感"
)
_CN_PUNCT = set("，。！？；：、（）《》“”‘’…—·「」『』【】")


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
    # 无 BOM 的 UTF-16：ASCII 字符会带 NUL。中文为主时 NUL 比例可能很低，
    # 所以门槛从 25% 降到 2%，并按 NUL 落在奇数位还是偶数位判断字节序。
    if sample:
        even = sample[0::2].count(0)
        odd = sample[1::2].count(0)
        pairs = max(1, len(sample) // 2)
        if max(even, odd) >= max(2, int(pairs * 0.02)):
            return "utf-16-be" if even > odd else "utf-16-le"
    return None


def _text_score(text: str) -> float:
    """给解码结果打分：常用汉字/其它汉字/ASCII/中文标点加分，控制字符和怪符号扣分。"""
    sample = text[:4096]
    if not sample:
        return -1.0
    common = cjk = ascii_ok = punct = 0
    for ch in sample:
        if ch in _COMMON_CJK:
            common += 1
        elif "一" <= ch <= "鿿":
            cjk += 1
        elif ch.isascii() and (ch.isprintable() or ch in "\r\n\t"):
            ascii_ok += 1
        elif ch in _CN_PUNCT:
            punct += 1
    good = common * 2 + cjk + ascii_ok + punct
    weird = len(sample) - (common + cjk + ascii_ok + punct)
    return (good - weird * 2) / len(sample)


def _plausible_text(text: str) -> bool:
    """这段解码结果像正常文本吗？

    随机字节按 UTF-16 解码几乎总能得到「一堆汉字」，光看 CJK 比例区分不了；
    正常中文里常用字的比例不会低，纯英文则 ASCII 比例很高，两个都不满足就拒绝。
    """
    sample = text[:4096]
    if not sample:
        return False
    common = sum(1 for ch in sample if ch in _COMMON_CJK) / len(sample)
    ascii_ok = sum(1 for ch in sample
                   if ch.isascii() and (ch.isprintable() or ch in "\r\n\t")) / len(sample)
    return common >= 0.02 or ascii_ok >= 0.5


def _decode_unknown(raw: bytes) -> str | None:
    """没有 BOM 也判断不出时，在 GBK / UTF-16 之间挑一个「更像正常文本」的解码。

    这是为了无 BOM 的 UTF-16 中文：旧逻辑会直接按 GBK 解出乱码并入库。
    两个候选都不像正常文本时返回 None（宁可不索引，也不存乱码）。
    """
    candidates: list[tuple[str, str]] = []
    for encoding in ("gbk", "utf-16-le", "utf-16-be"):
        if encoding.startswith("utf-16") and len(raw) % 2:
            continue
        try:
            text = raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
        if _plausible_text(text):
            candidates.append((encoding, text))
    if not candidates:
        return None

    gbk = next((text for enc, text in candidates if enc == "gbk"), None)
    best_enc, best_text = max(candidates, key=lambda item: _text_score(item[1]))
    best_score = _text_score(best_text)
    if gbk is not None:
        gbk_score = _text_score(gbk)
        if best_enc.startswith("utf-16") and best_score > gbk_score + 0.2:
            return best_text
        return gbk if gbk_score > 0.2 else (best_text if best_score > 0.2 else None)
    return best_text if best_score > 0.2 else None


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
    if truncated and len(raw) % 2:
        # 截断可能把 UTF-16 的最后一个字符切成半个；去掉半个字节再做探测
        raw = raw[:-1]

    encoding = _detect_encoding(raw)
    if encoding:
        try:
            text = raw.decode(encoding, "ignore")
        except LookupError:
            text = None
        if text is not None:
            has_bom = raw.startswith((b"\xff\xfe", b"\xfe\xff",
                                      b"\x00\x00\xfe\xff"))
            # 无 BOM 的 UTF-16 是猜的：猜出来的结果不像正常文本就宁可放弃
            if has_bom or not encoding.startswith("utf-16") \
                    or _plausible_text(text):
                return text + _TRUNCATED_NOTE if truncated else text

    try:
        text = raw.decode("utf-8")
        return text + _TRUNCATED_NOTE if truncated else text
    except (UnicodeDecodeError, LookupError):
        pass

    text = _decode_unknown(raw)
    if text is None:
        log.info("无法识别文本编码，跳过索引：%s", path.name)
        return None
    return text + _TRUNCATED_NOTE if truncated else text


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
