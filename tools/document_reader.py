# -*- coding: utf-8 -*-
"""Bounded, pure-Python text extraction for Office and PDF documents.

Supports .xlsx/.xlsm (openpyxl), .xls (xlrd), .docx (python-docx),
.doc (pure-Python OLE2 97-2003 / RTF / HTML-MHTML / WordML / renamed docx),
and optionally .pptx/.pdf when the corresponding library is installed.
Never imports Qt or UI modules. Enforces strict size, sheet, row, column,
and output-character limits so large files cannot freeze or OOM.
"""

from __future__ import annotations

from collections import OrderedDict
import email
import hashlib
from html.parser import HTMLParser
import os
import re
import struct
import threading
from typing import Any
import xml.etree.ElementTree as ET

DOCUMENT_EXTENSIONS = frozenset({'.xlsx', '.xlsm', '.xls', '.docx', '.doc', '.pptx', '.pdf'})
OFFICE_GUARANTEED_EXTENSIONS = frozenset({'.xlsx', '.xlsm', '.xls', '.docx', '.doc'})

MAX_DOCUMENT_FILE_SIZE = 30 * 1024 * 1024  # 30 MB binary cap
MAX_DOCUMENT_TEXT_CHARS = 200_000
MAX_EXCEL_SHEETS = 20
MAX_EXCEL_ROWS_PER_SHEET = 400
MAX_EXCEL_COLS_PER_ROW = 40
MAX_CELL_TEXT_CHARS = 300
MAX_DOCX_PARAGRAPHS = 4000
MAX_DOCX_TABLES = 120
MAX_DOCX_TABLE_ROWS = 400
MAX_PDF_PAGES = 80

_DOC_CACHE_SLOTS = 8
_DOC_CACHE_LOCK = threading.Lock()
_DOC_CACHE: OrderedDict[tuple[str, int, int, int, int], dict[str, Any]] = OrderedDict()

_OLE2_MAGIC = b'\xD0\xCF\x11\xE0\xA1\xB1\x1A\xE1'
_ZIP_MAGIC = b'PK\x03\x04'
_W_NS = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
_MC_NS = 'http://schemas.openxmlformats.org/markup-compatibility/2006'
_HEADING_STYLE_RE = re.compile(r'(?:heading|标题|title\s*level)\s*([1-6])', re.IGNORECASE)


def clear_document_cache() -> None:
    """Clear the bounded in-memory document extraction LRU cache."""
    with _DOC_CACHE_LOCK:
        _DOC_CACHE.clear()


def is_document_file(path: str) -> bool:
    ext = os.path.splitext(str(path or ''))[1].lower()
    return ext in DOCUMENT_EXTENSIONS


def _clean_cell(value: Any) -> str:
    if value is None:
        return ''
    text = str(value).replace('\r\n', '\n').replace('\r', '\n').replace('\n', ' ').replace('|', '\\|').strip()
    if len(text) > MAX_CELL_TEXT_CHARS:
        text = text[: MAX_CELL_TEXT_CHARS - 1] + '…'
    return text


def _read_xlsx(path: str, max_chars: int) -> tuple[str, bool, str]:
    try:
        import openpyxl
    except ImportError:
        return '', False, '当前环境未安装 openpyxl，无法读取 .xlsx 文件'
    wb = None
    try:
        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        sheet_names = list(wb.sheetnames or ())
        lines: list[str] = [f'# Excel 工作簿: {os.path.basename(path)}（共 {len(sheet_names)} 个工作表）']
        total_chars = len(lines[0])
        truncated = False
        for sheet_idx, sheet_name in enumerate(sheet_names):
            if sheet_idx >= MAX_EXCEL_SHEETS:
                lines.append(f'\n> （仅展示前 {MAX_EXCEL_SHEETS} 个工作表，其余 {len(sheet_names) - MAX_EXCEL_SHEETS} 个已省略）')
                truncated = True
                break
            ws = wb[sheet_name]
            header_line = f'\n## Sheet {sheet_idx + 1}: {sheet_name}'
            lines.append(header_line)
            total_chars += len(header_line) + 1
            row_count = 0
            emitted_rows = 0
            for raw_row in ws.iter_rows(values_only=True):
                row_count += 1
                if row_count > MAX_EXCEL_ROWS_PER_SHEET:
                    lines.append(f'> （工作表「{sheet_name}」仅展示前 {MAX_EXCEL_ROWS_PER_SHEET} 行，后续行已截断）')
                    truncated = True
                    break
                cells = [_clean_cell(v) for v in raw_row[:MAX_EXCEL_COLS_PER_ROW]]
                while cells and not cells[-1]:
                    cells.pop()
                if not cells:
                    continue
                if len(raw_row) > MAX_EXCEL_COLS_PER_ROW:
                    cells.append(f'…(+{len(raw_row) - MAX_EXCEL_COLS_PER_ROW}列)')
                row_line = f'| R{row_count} | ' + ' | '.join(cells) + ' |'
                if total_chars + len(row_line) + 1 > max_chars:
                    lines.append('> （文档提取内容已达字符上限，后续已截断）')
                    truncated = True
                    break
                lines.append(row_line)
                total_chars += len(row_line) + 1
                emitted_rows += 1
            if emitted_rows == 0:
                lines.append('（空工作表）')
            if total_chars >= max_chars:
                break
        return '\n'.join(lines), truncated, ''
    except Exception as exc:
        return '', False, f'读取 Excel (.xlsx) 失败: {type(exc).__name__}'
    finally:
        if wb is not None:
            try:
                wb.close()
            except Exception:
                pass


def _read_xls(path: str, max_chars: int) -> tuple[str, bool, str]:
    try:
        import xlrd
    except ImportError:
        return '', False, '当前环境未安装 xlrd，无法读取 .xls 文件'
    try:
        book = xlrd.open_workbook(path)
        sheet_names = list(book.sheet_names() or ())
        lines: list[str] = [f'# Excel 工作簿: {os.path.basename(path)}（共 {len(sheet_names)} 个工作表）']
        total_chars = len(lines[0])
        truncated = False
        for sheet_idx, sheet_name in enumerate(sheet_names):
            if sheet_idx >= MAX_EXCEL_SHEETS:
                lines.append(f'\n> （仅展示前 {MAX_EXCEL_SHEETS} 个工作表，其余 {len(sheet_names) - MAX_EXCEL_SHEETS} 个已省略）')
                truncated = True
                break
            sheet = book.sheet_by_index(sheet_idx)
            header_line = f'\n## Sheet {sheet_idx + 1}: {sheet_name}（{sheet.nrows} 行 × {sheet.ncols} 列）'
            lines.append(header_line)
            total_chars += len(header_line) + 1
            max_r = min(sheet.nrows, MAX_EXCEL_ROWS_PER_SHEET)
            max_c = min(sheet.ncols, MAX_EXCEL_COLS_PER_ROW)
            emitted_rows = 0
            for r in range(max_r):
                cells = [_clean_cell(sheet.cell_value(r, c)) for c in range(max_c)]
                while cells and not cells[-1]:
                    cells.pop()
                if not cells:
                    continue
                if sheet.ncols > MAX_EXCEL_COLS_PER_ROW:
                    cells.append(f'…(+{sheet.ncols - MAX_EXCEL_COLS_PER_ROW}列)')
                row_line = f'| R{r + 1} | ' + ' | '.join(cells) + ' |'
                if total_chars + len(row_line) + 1 > max_chars:
                    lines.append('> （文档提取内容已达字符上限，后续已截断）')
                    truncated = True
                    break
                lines.append(row_line)
                total_chars += len(row_line) + 1
                emitted_rows += 1
            if sheet.nrows > MAX_EXCEL_ROWS_PER_SHEET:
                lines.append(f'> （工作表「{sheet_name}」共 {sheet.nrows} 行，仅展示前 {MAX_EXCEL_ROWS_PER_SHEET} 行）')
                truncated = True
            if emitted_rows == 0:
                lines.append('（空工作表）')
            if total_chars >= max_chars:
                break
        return '\n'.join(lines), truncated, ''
    except Exception as exc:
        return '', False, f'读取 Excel (.xls) 失败: {type(exc).__name__}'


# ── Word (.docx / .doc) 结构化提取（供聊天、Agent 与自我学习共用） ──────

def _wtag(local: str) -> str:
    return f'{{{_W_NS}}}{local}'


def _mctag(local: str) -> str:
    return f'{{{_MC_NS}}}{local}'


def _docx_heading_level(paragraph: Any) -> int:
    style_obj = getattr(paragraph, 'style', None)
    style_name = str(getattr(style_obj, 'name', '') or '').strip()
    style_id = str(getattr(style_obj, 'style_id', '') or '').strip()
    for candidate in (style_name, style_id):
        low = candidate.casefold()
        if not low:
            continue
        if low in ('title', '标题'):
            return 1
        if low in ('subtitle', '副标题'):
            return 2
        m = _HEADING_STYLE_RE.search(candidate)
        if m:
            return max(1, min(6, int(m.group(1))))
    # Fallback: XML outlineLvl on paragraph or style
    el = getattr(paragraph, '_p', None)
    if el is not None:
        ppr = el.find(_wtag('pPr'))
        if ppr is not None:
            ol = ppr.find(_wtag('outlineLvl'))
            if ol is not None:
                raw_val = ol.get(_wtag('val')) or ol.get('val')
                if raw_val is not None and str(raw_val).isdigit():
                    lvl = int(raw_val)
                    if 0 <= lvl <= 5:
                        return lvl + 1
    return 0


def _docx_is_list_item(paragraph: Any) -> bool:
    el = getattr(paragraph, '_p', None)
    if el is not None:
        ppr = el.find(_wtag('pPr'))
        if ppr is not None and ppr.find(_wtag('numPr')) is not None:
            return True
    style_name = str(getattr(getattr(paragraph, 'style', None), 'name', '') or '').casefold()
    return 'list' in style_name or '列表' in style_name


def _extract_docx_textbox_texts(p_el: Any) -> list[str]:
    """Extract text from DrawingML/VML textboxes inside a paragraph without mc:Fallback duplicates."""
    if p_el is None:
        return []
    out: list[str] = []
    fallback_tag = _mctag('Fallback')
    txbx_tag = _wtag('txbxContent')
    p_tag = _wtag('p')
    t_tag = _wtag('t')

    def _walk(node: Any) -> None:
        for child in node:
            tag = str(getattr(child, 'tag', '') or '')
            if tag == fallback_tag:
                continue
            if tag == txbx_tag:
                for sub_p in child.iter(p_tag):
                    txt = ''.join((t.text or '') for t in sub_p.iter(t_tag)).strip()
                    if txt:
                        out.append(txt)
                continue
            _walk(child)

    _walk(p_el)
    return out


def _extract_docx_runs(paragraph: Any) -> list[dict[str, Any]]:
    runs_out: list[dict[str, Any]] = []
    for run in getattr(paragraph, 'runs', ()) or ():
        txt = str(getattr(run, 'text', '') or '')
        if not txt:
            continue
        runs_out.append({
            'text': txt,
            'bold': bool(getattr(run, 'bold', False)),
            'italic': bool(getattr(run, 'italic', False)),
        })
    return runs_out


def _extract_xml_cell_text(tc_el: Any) -> str:
    p_tag = _wtag('p')
    t_tag = _wtag('t')
    br_tag = _wtag('br')
    tab_tag = _wtag('tab')
    para_texts: list[str] = []
    for p in tc_el.findall(p_tag):
        parts: list[str] = []
        for node in p.iter():
            tag = str(getattr(node, 'tag', '') or '')
            if tag == t_tag and node.text:
                parts.append(node.text)
            elif tag == br_tag:
                parts.append('\n')
            elif tag == tab_tag:
                parts.append('\t')
        line = ''.join(parts).strip()
        if line:
            para_texts.append(line)
    # Also capture nested table text if any
    for nested_tbl in tc_el.findall(_wtag('tbl')):
        for tr in nested_tbl.findall(_wtag('tr')):
            sub_cells = []
            for sub_tc in tr.findall(_wtag('tc')):
                sub_txt = ''.join((t.text or '') for t in sub_tc.iter(t_tag)).strip()
                if sub_txt:
                    sub_cells.append(sub_txt)
            if sub_cells:
                para_texts.append(' / '.join(sub_cells))
    return '\n'.join(para_texts).strip()


def _extract_docx_table_grid(tbl_el: Any, max_rows: int = MAX_DOCX_TABLE_ROWS) -> tuple[list[list[dict[str, Any]]], bool]:
    """Extract table rows from XML directly, deduplicating horizontally/vertically merged cells."""
    rows_out: list[list[dict[str, Any]]] = []
    truncated = False
    tr_list = list(tbl_el.findall(_wtag('tr')))
    if len(tr_list) > max_rows:
        tr_list = tr_list[:max_rows]
        truncated = True
    # Track active vertical merge owners by logical column index: col -> cell_dict
    active_vmerge: dict[int, dict[str, Any]] = {}
    for r_idx, tr in enumerate(tr_list):
        row_cells: list[dict[str, Any]] = []
        col_cursor = 0
        next_vmerge: dict[int, dict[str, Any]] = {}
        for tc in tr.findall(_wtag('tc'))[:MAX_EXCEL_COLS_PER_ROW]:
            tcpr = tc.find(_wtag('tcPr'))
            colspan = 1
            vmerge_state = None  # None | 'restart' | 'continue'
            if tcpr is not None:
                gs = tcpr.find(_wtag('gridSpan'))
                if gs is not None:
                    raw_span = gs.get(_wtag('val')) or gs.get('val')
                    if raw_span and str(raw_span).isdigit():
                        colspan = max(1, int(raw_span))
                vm = tcpr.find(_wtag('vMerge'))
                if vm is not None:
                    val = str(vm.get(_wtag('val')) or vm.get('val') or '').casefold()
                    vmerge_state = 'restart' if val == 'restart' else 'continue'
            text = _extract_xml_cell_text(tc)
            if vmerge_state == 'continue' and col_cursor in active_vmerge:
                owner = active_vmerge[col_cursor]
                owner['rowspan'] = int(owner.get('rowspan', 1)) + 1
                next_vmerge[col_cursor] = owner
                row_cells.append({
                    'text': '',
                    'colspan': colspan,
                    'rowspan': 1,
                    'vmerge_continue': True,
                    'header': r_idx == 0,
                })
            else:
                cell_obj = {
                    'text': text,
                    'colspan': colspan,
                    'rowspan': 1,
                    'vmerge_continue': False,
                    'header': r_idx == 0,
                }
                row_cells.append(cell_obj)
                if vmerge_state == 'restart':
                    next_vmerge[col_cursor] = cell_obj
            col_cursor += colspan
        active_vmerge = next_vmerge
        if row_cells:
            rows_out.append(row_cells)
    return rows_out, truncated


def _iter_docx_blocks(document: Any):
    """Yield ('paragraph', Paragraph) and ('table', Table) in exact XML body order."""
    body = getattr(getattr(document, 'element', None), 'body', None)
    if body is not None:
        try:
            from docx.table import Table
            from docx.text.paragraph import Paragraph

            yielded = False
            for child in body.iterchildren():
                tag = str(getattr(child, 'tag', '') or '')
                if tag.endswith('}p') or tag == 'p':
                    yielded = True
                    yield 'paragraph', Paragraph(child, document)
                elif tag.endswith('}tbl') or tag == 'tbl':
                    yielded = True
                    yield 'table', Table(child, document)
            if yielded:
                return
        except Exception:
            pass
    for para in getattr(document, 'paragraphs', ()) or ():
        yield 'paragraph', para
    for table in getattr(document, 'tables', ()) or ():
        yield 'table', table


def _extract_docx_blocks(path: str, max_chars: int) -> tuple[list[dict[str, Any]], bool, str]:
    try:
        import docx
    except ImportError:
        return [], False, '当前环境未安装 python-docx，无法读取 .docx 文件'
    try:
        document = docx.Document(path)
    except Exception as exc:
        return [], False, f'读取 Word (.docx) 失败: {type(exc).__name__}'

    blocks: list[dict[str, Any]] = []
    total_chars = 0
    truncated = False
    para_count = 0
    table_count = 0

    for kind, item in _iter_docx_blocks(document):
        if kind == 'paragraph':
            text = str(getattr(item, 'text', '') or '').strip()
            txbx_lines = _extract_docx_textbox_texts(getattr(item, '_p', None))
            if text:
                para_count += 1
                if para_count > MAX_DOCX_PARAGRAPHS:
                    truncated = True
                    break
                level = _docx_heading_level(item)
                is_list = _docx_is_list_item(item) and level == 0
                if level > 0:
                    block = {'kind': 'heading', 'level': level, 'text': text}
                else:
                    block = {
                        'kind': 'paragraph',
                        'text': text,
                        'runs': _extract_docx_runs(item),
                        'list_item': is_list,
                    }
                if total_chars + len(text) + 4 > max_chars:
                    truncated = True
                    break
                blocks.append(block)
                total_chars += len(text) + 2
            for t_line in txbx_lines:
                if t_line and t_line != text:
                    if total_chars + len(t_line) + 4 > max_chars:
                        truncated = True
                        break
                    blocks.append({'kind': 'paragraph', 'text': t_line, 'runs': [], 'list_item': False})
                    total_chars += len(t_line) + 2
            if truncated:
                break
        elif kind == 'table':
            table_count += 1
            if table_count > MAX_DOCX_TABLES:
                truncated = True
                break
            tbl_el = getattr(item, '_tbl', None)
            if tbl_el is not None:
                grid, tbl_trunc = _extract_docx_table_grid(tbl_el)
                if tbl_trunc:
                    truncated = True
            else:
                grid = []
                for r_idx, row in enumerate(getattr(item, 'rows', ())[:MAX_DOCX_TABLE_ROWS]):
                    grid.append([
                        {'text': str(c.text or '').strip(), 'colspan': 1, 'rowspan': 1, 'vmerge_continue': False, 'header': r_idx == 0}
                        for c in row.cells[:MAX_EXCEL_COLS_PER_ROW]
                    ])
            if not grid:
                continue
            tbl_chars = sum(len(str(c.get('text', ''))) + 3 for row in grid for c in row)
            if total_chars + tbl_chars > max_chars and blocks:
                # Emit partial rows up to budget
                kept_rows: list[list[dict[str, Any]]] = []
                for row in grid:
                    rc = sum(len(str(c.get('text', ''))) + 3 for c in row)
                    if total_chars + rc > max_chars:
                        truncated = True
                        break
                    kept_rows.append(row)
                    total_chars += rc
                if kept_rows:
                    blocks.append({'kind': 'table', 'rows': kept_rows})
                if truncated:
                    break
            else:
                blocks.append({'kind': 'table', 'rows': grid})
                total_chars += tbl_chars

    return blocks, truncated, ''


# ── Pure-Python .doc reader (OLE2 CFBF 97-2003 / RTF / HTML-MHTML / WordML) ──

_RTF_SKIP_DESTS = frozenset({
    'fonttbl', 'colortbl', 'stylesheet', 'pict', 'object', 'info', 'header', 'footer',
    'headerl', 'headerr', 'headerf', 'footerl', 'footerr', 'footerf', 'listtable',
    'listoverridetable', 'rsidtbl', 'themedata', 'colorschememapping', 'datastore',
    'latentstyles', 'xmlnstbl', 'generator', 'mmathPr', 'fldinst', 'bkmkstart', 'bkmkend',
    'xe', 'tc', 'rxe', 'datafield', 'blipuid', 'nonshppict', 'shppict',
})


def _extract_rtf_blocks(raw: bytes, max_chars: int) -> tuple[list[dict[str, Any]], bool, str]:
    try:
        text_src = raw.decode('latin-1')
    except Exception:
        return [], False, '无法解码 RTF 格式 .doc 文件'
    cpg_match = re.search(r'\\ansicpg(\d+)', text_src[:4096])
    codepage = 'gb18030'
    if cpg_match:
        cp_num = cpg_match.group(1)
        codepage = {'936': 'gb18030', '950': 'big5', '1252': 'cp1252', '65001': 'utf-8'}.get(cp_num, f'cp{cp_num}')

    stack: list[tuple[int, bool]] = []
    uc_skip = 1
    ignorable = False
    out_chars: list[str] = []
    hex_buf = bytearray()
    i = 0
    n = len(text_src)

    def _flush_hex() -> None:
        if not hex_buf:
            return
        try:
            decoded = bytes(hex_buf).decode(codepage, errors='ignore')
        except LookupError:
            decoded = bytes(hex_buf).decode('gb18030', errors='ignore')
        if not ignorable:
            out_chars.append(decoded)
        hex_buf.clear()

    while i < n and len(out_chars) < max_chars + 4000:
        ch = text_src[i]
        if ch == '{':
            _flush_hex()
            stack.append((uc_skip, ignorable))
            i += 1
            continue
        if ch == '}':
            _flush_hex()
            if stack:
                uc_skip, ignorable = stack.pop()
            i += 1
            continue
        if ch in ('\r', '\n'):
            i += 1
            continue
        if ch == '\\':
            i += 1
            if i >= n:
                break
            nxt = text_src[i]
            if nxt == "'":
                if i + 2 < n:
                    try:
                        hex_buf.append(int(text_src[i + 1:i + 3], 16))
                    except ValueError:
                        pass
                    i += 3
                else:
                    i += 1
                continue
            _flush_hex()
            if nxt in ('\\', '{', '}'):
                if not ignorable:
                    out_chars.append(nxt)
                i += 1
                continue
            if nxt == '*':
                ignorable = True
                i += 1
                continue
            if nxt == '~':
                if not ignorable:
                    out_chars.append(' ')
                i += 1
                continue
            if nxt in ('-', '_'):
                if not ignorable:
                    out_chars.append('-' if nxt == '_' else '')
                i += 1
                continue
            if not nxt.isalpha():
                i += 1
                continue
            start = i
            while i < n and text_src[i].isalpha():
                i += 1
            word = text_src[start:i]
            param_str = ''
            if i < n and (text_src[i] == '-' or text_src[i].isdigit()):
                p_start = i
                if text_src[i] == '-':
                    i += 1
                while i < n and text_src[i].isdigit():
                    i += 1
                param_str = text_src[p_start:i]
            if i < n and text_src[i] == ' ':
                i += 1
            if word in _RTF_SKIP_DESTS:
                ignorable = True
                continue
            if word == 'uc' and param_str:
                try:
                    uc_skip = max(0, int(param_str))
                except ValueError:
                    pass
                continue
            if ignorable:
                continue
            if word == 'u' and param_str:
                try:
                    code = int(param_str)
                    if code < 0:
                        code += 65536
                    if 0 <= code <= 0x10FFFF:
                        out_chars.append(chr(code))
                except ValueError:
                    pass
                # Skip uc_skip fallback chars
                skipped = 0
                while skipped < uc_skip and i < n:
                    if text_src[i] == '\\' and i + 1 < n and text_src[i + 1] == "'" and i + 3 < n:
                        i += 4
                        skipped += 1
                    elif text_src[i] in ('{', '}'):
                        break
                    else:
                        i += 1
                        skipped += 1
            elif word in ('par', 'line'):
                out_chars.append('\n')
            elif word == 'tab':
                out_chars.append('\t')
            elif word == 'cell':
                out_chars.append('\x07')
            elif word == 'row':
                out_chars.append('\x1E')
            continue
        _flush_hex()
        if not ignorable:
            out_chars.append(ch)
        i += 1

    _flush_hex()
    full_text = ''.join(out_chars)
    blocks, truncated = _text_with_table_markers_to_blocks(full_text, max_chars)
    return blocks, truncated, '' if blocks else 'RTF 文档中未提取到有效文本'


def _decode_bytes_smart(raw: bytes, hinted_charset: str = '') -> str:
    if raw.startswith(b'\xef\xbb\xbf'):
        return raw.decode('utf-8-sig', errors='ignore')
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        return raw.decode('utf-16', errors='ignore')
    candidates = []
    if hinted_charset:
        candidates.append(hinted_charset)
    # Check HTML meta charset
    m = re.search(br'charset\s*=\s*["\']?([a-zA-Z0-9_\-]+)', raw[:4096], re.IGNORECASE)
    if m:
        candidates.append(m.group(1).decode('ascii', errors='ignore'))
    candidates.extend(['utf-8', 'gb18030', 'cp1252'])
    for enc in candidates:
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode('utf-8', errors='ignore')


def _extract_html_blocks(html_text: str, max_chars: int) -> tuple[list[dict[str, Any]], bool, str]:
    class _DocHtmlParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.blocks: list[dict[str, Any]] = []
            self.skip = 0
            self.in_table = 0
            self.cur_table: list[list[dict[str, Any]]] | None = None
            self.cur_row: list[dict[str, Any]] | None = None
            self.cur_cell: dict[str, Any] | None = None
            self.cur_cell_buf: list[str] = []
            self.cur_heading = 0
            self.cur_buf: list[str] = []

        def _flush_para(self) -> None:
            text = re.sub(r'[ \t]+', ' ', ''.join(self.cur_buf)).strip()
            self.cur_buf.clear()
            if not text:
                self.cur_heading = 0
                return
            if self.cur_heading > 0:
                self.blocks.append({'kind': 'heading', 'level': self.cur_heading, 'text': text})
            else:
                self.blocks.append({'kind': 'paragraph', 'text': text, 'runs': [], 'list_item': False})
            self.cur_heading = 0

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            t = tag.lower()
            if t in ('style', 'script', 'head', 'xml', 'title'):
                self.skip += 1
                return
            if self.skip:
                return
            attr_map = {k.lower(): (v or '') for k, v in attrs}
            if t == 'table':
                if self.in_table == 0:
                    self._flush_para()
                    self.cur_table = []
                self.in_table += 1
            elif t == 'tr' and self.in_table == 1 and self.cur_table is not None:
                self.cur_row = []
            elif t in ('td', 'th') and self.in_table == 1 and self.cur_row is not None:
                try:
                    cspan = max(1, int(attr_map.get('colspan') or 1))
                except ValueError:
                    cspan = 1
                try:
                    rspan = max(1, int(attr_map.get('rowspan') or 1))
                except ValueError:
                    rspan = 1
                self.cur_cell = {'text': '', 'colspan': cspan, 'rowspan': rspan, 'vmerge_continue': False, 'header': t == 'th'}
                self.cur_cell_buf = []
            elif self.in_table == 0:
                if t in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6'):
                    self._flush_para()
                    self.cur_heading = int(t[1])
                elif t in ('p', 'div', 'li', 'blockquote', 'pre'):
                    self._flush_para()
                elif t == 'br':
                    self.cur_buf.append('\n')
            elif t == 'br' and self.cur_cell is not None:
                self.cur_cell_buf.append('\n')

        def handle_endtag(self, tag: str) -> None:
            t = tag.lower()
            if t in ('style', 'script', 'head', 'xml', 'title'):
                if self.skip:
                    self.skip -= 1
                return
            if self.skip:
                return
            if t in ('td', 'th') and self.in_table == 1 and self.cur_cell is not None and self.cur_row is not None:
                self.cur_cell['text'] = re.sub(r'[ \t]+', ' ', ''.join(self.cur_cell_buf)).strip()
                self.cur_row.append(self.cur_cell)
                self.cur_cell = None
                self.cur_cell_buf = []
            elif t == 'tr' and self.in_table == 1 and self.cur_row is not None and self.cur_table is not None:
                if self.cur_row:
                    self.cur_table.append(self.cur_row)
                self.cur_row = None
            elif t == 'table' and self.in_table > 0:
                self.in_table -= 1
                if self.in_table == 0 and self.cur_table:
                    if self.cur_table:
                        for cell in self.cur_table[0]:
                            cell['header'] = True
                    self.blocks.append({'kind': 'table', 'rows': self.cur_table[:MAX_DOCX_TABLE_ROWS]})
                    self.cur_table = None
            elif self.in_table == 0 and t in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'p', 'div', 'li', 'blockquote', 'pre'):
                self._flush_para()

        def handle_data(self, data: str) -> None:
            if self.skip:
                return
            if self.cur_cell is not None:
                self.cur_cell_buf.append(data)
            elif self.in_table == 0:
                self.cur_buf.append(data)

    parser = _DocHtmlParser()
    parser.feed(html_text)
    parser._flush_para()
    return _truncate_blocks(parser.blocks, max_chars)


def _extract_wordml_blocks(raw: bytes, max_chars: int) -> tuple[list[dict[str, Any]], bool, str]:
    text_xml = _decode_bytes_smart(raw)
    try:
        root = ET.fromstring(text_xml)
    except ET.ParseError:
        return _extract_html_blocks(text_xml, max_chars)
    blocks: list[dict[str, Any]] = []
    # Find body element (supports both WordML 2003 and OOXML namespaces)
    body = None
    for el in root.iter():
        if el.tag.endswith('}body') or el.tag == 'body':
            body = el
            break
    if body is None:
        return _extract_html_blocks(text_xml, max_chars)

    def _collect_text(node: ET.Element) -> str:
        parts = []
        for sub in node.iter():
            local = sub.tag.rsplit('}', 1)[-1]
            if local == 't' and sub.text:
                parts.append(sub.text)
            elif local == 'br':
                parts.append('\n')
            elif local == 'tab':
                parts.append('\t')
        return ''.join(parts).strip()

    def _walk_container(container: ET.Element) -> None:
        for child in container:
            local = child.tag.rsplit('}', 1)[-1]
            if local == 'sect':
                _walk_container(child)
            elif local == 'p':
                txt = _collect_text(child)
                if txt:
                    blocks.append({'kind': 'paragraph', 'text': txt, 'runs': [], 'list_item': False})
            elif local == 'tbl':
                rows_grid = []
                for tr in child:
                    if tr.tag.rsplit('}', 1)[-1] != 'tr':
                        continue
                    row_cells = []
                    for tc in tr:
                        if tc.tag.rsplit('}', 1)[-1] != 'tc':
                            continue
                        row_cells.append({
                            'text': _collect_text(tc),
                            'colspan': 1,
                            'rowspan': 1,
                            'vmerge_continue': False,
                            'header': len(rows_grid) == 0,
                        })
                    if row_cells:
                        rows_grid.append(row_cells)
                if rows_grid:
                    blocks.append({'kind': 'table', 'rows': rows_grid[:MAX_DOCX_TABLE_ROWS]})

    _walk_container(body)
    return _truncate_blocks(blocks, max_chars)


class _Ole2CompoundFile:
    """Minimal, bounded pure-Python OLE2 / CFBF reader for legacy .doc files."""

    _ENDOFCHAIN = 0xFFFFFFFE
    _FREESECT = 0xFFFFFFFF

    def __init__(self, data: bytes):
        if len(data) < 512 or not data.startswith(_OLE2_MAGIC):
            raise ValueError('Not an OLE2 compound file')
        self._data = data
        self._sector_shift = struct.unpack_from('<H', data, 0x1E)[0]
        self._mini_shift = struct.unpack_from('<H', data, 0x20)[0]
        if self._sector_shift not in (9, 12) or self._mini_shift > self._sector_shift:
            raise ValueError('Invalid OLE2 sector shift')
        self._sector_size = 1 << self._sector_shift
        self._mini_size = 1 << self._mini_shift
        self._num_fat = struct.unpack_from('<I', data, 0x2C)[0]
        self._dir_start = struct.unpack_from('<I', data, 0x30)[0]
        self._mini_cutoff = struct.unpack_from('<I', data, 0x38)[0]
        self._minifat_start = struct.unpack_from('<I', data, 0x3C)[0]
        self._num_minifat = struct.unpack_from('<I', data, 0x40)[0]
        self._difat_start = struct.unpack_from('<I', data, 0x44)[0]
        self._num_difat = struct.unpack_from('<I', data, 0x48)[0]

        self._fat = self._load_fat()
        self._minifat = self._load_minifat()
        self._entries, self._root_stream = self._load_directory()

    def _sector_bytes(self, sid: int) -> bytes:
        offset = 512 + sid * self._sector_size
        if offset < 0 or offset >= len(self._data):
            return b''
        return self._data[offset:offset + self._sector_size]

    def _load_fat(self) -> list[int]:
        fat_sectors: list[int] = []
        for idx in range(109):
            sid = struct.unpack_from('<I', self._data, 0x4C + idx * 4)[0]
            if sid not in (self._FREESECT, self._ENDOFCHAIN):
                fat_sectors.append(sid)
        dif = self._difat_start
        visited: set[int] = set()
        entries_per_sector = self._sector_size // 4
        steps = 0
        while dif not in (self._FREESECT, self._ENDOFCHAIN) and dif not in visited and steps < max(1, self._num_difat + 4):
            visited.add(dif)
            steps += 1
            sec = self._sector_bytes(dif)
            if len(sec) < self._sector_size:
                break
            vals = struct.unpack_from(f'<{entries_per_sector}I', sec, 0)
            for sid in vals[:-1]:
                if sid not in (self._FREESECT, self._ENDOFCHAIN):
                    fat_sectors.append(sid)
            dif = vals[-1]
        if self._num_fat and len(fat_sectors) > self._num_fat:
            fat_sectors = fat_sectors[:self._num_fat]
        fat: list[int] = []
        for sid in fat_sectors:
            sec = self._sector_bytes(sid)
            if len(sec) < self._sector_size:
                continue
            fat.extend(struct.unpack_from(f'<{entries_per_sector}I', sec, 0))
        return fat

    def _read_chain(self, start_sid: int, fat: list[int], sec_size: int, source: bytes | None, max_len: int | None = None) -> bytes:
        if start_sid in (self._FREESECT, self._ENDOFCHAIN):
            return b''
        chunks: list[bytes] = []
        sid = start_sid
        visited: set[int] = set()
        total = 0
        limit = max_len if max_len is not None else len(self._data)
        while sid not in (self._FREESECT, self._ENDOFCHAIN) and sid not in visited and sid < len(fat):
            visited.add(sid)
            if source is None:
                chunk = self._sector_bytes(sid)
            else:
                off = sid * sec_size
                chunk = source[off:off + sec_size]
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total >= limit:
                break
            sid = fat[sid]
        blob = b''.join(chunks)
        return blob[:max_len] if max_len is not None else blob

    def _load_minifat(self) -> list[int]:
        if self._minifat_start in (self._FREESECT, self._ENDOFCHAIN) or not self._num_minifat:
            return []
        raw = self._read_chain(self._minifat_start, self._fat, self._sector_size, None, self._num_minifat * self._sector_size)
        count = len(raw) // 4
        return list(struct.unpack_from(f'<{count}I', raw, 0)) if count else []

    def _load_directory(self) -> tuple[dict[str, tuple[int, int, int]], bytes]:
        dir_raw = self._read_chain(self._dir_start, self._fat, self._sector_size, None)
        entries: dict[str, tuple[int, int, int]] = {}
        root_start = self._ENDOFCHAIN
        root_size = 0
        for off in range(0, len(dir_raw) - 127, 128):
            obj_type = dir_raw[off + 66]
            if obj_type not in (2, 5):
                continue
            name_len = struct.unpack_from('<H', dir_raw, off + 64)[0]
            if name_len < 2 or name_len > 64:
                continue
            name = dir_raw[off:off + name_len - 2].decode('utf-16le', errors='ignore')
            start_sid = struct.unpack_from('<I', dir_raw, off + 116)[0]
            if self._sector_size == 512:
                stream_size = struct.unpack_from('<I', dir_raw, off + 120)[0]
            else:
                stream_size = struct.unpack_from('<Q', dir_raw, off + 120)[0]
            if obj_type == 5:
                root_start = start_sid
                root_size = stream_size
            else:
                entries[name.casefold()] = (start_sid, stream_size, obj_type)
        root_stream = self._read_chain(root_start, self._fat, self._sector_size, None, root_size) if root_size else b''
        return entries, root_stream

    def read_stream(self, name: str) -> bytes | None:
        meta = self._entries.get(name.casefold())
        if not meta:
            return None
        start_sid, stream_size, _obj_type = meta
        if stream_size <= 0:
            return b''
        if stream_size < self._mini_cutoff and self._root_stream and self._minifat:
            return self._read_chain(start_sid, self._minifat, self._mini_size, self._root_stream, stream_size)
        return self._read_chain(start_sid, self._fat, self._sector_size, None, stream_size)


def _strip_word_fields(text: str) -> str:
    """Strip MS-DOC field codes (0x13..0x14 instruction), keeping visible display text (0x14..0x15)."""
    out: list[str] = []
    # Stack entries: 'inst' (between 0x13 and 0x14) or 'val' (between 0x14 and 0x15)
    stack: list[str] = []
    for ch in text:
        if ch == '\x13':
            stack.append('inst')
        elif ch == '\x14':
            if stack:
                stack[-1] = 'val'
        elif ch == '\x15':
            if stack:
                stack.pop()
        else:
            if not stack or all(state == 'val' for state in stack):
                out.append(ch)
    return ''.join(out)


def _text_with_table_markers_to_blocks(raw_text: str, max_chars: int) -> tuple[list[dict[str, Any]], bool]:
    """Convert Word/RTF text containing \\r/\\n and \\x07 cell markers into ordered paragraph/table blocks."""
    cleaned = _strip_word_fields(raw_text)
    cleaned = cleaned.replace('\r\n', '\r').replace('\n', '\r')
    cleaned = cleaned.replace('\x0B', '\n')  # soft line break inside paragraph/cell
    # Strip non-text Word control markers (graphics, footnotes, page/section breaks), preserving \x07 (cell) and \x1E (row)
    cleaned = re.sub(r'[\x00-\x06\x08\x0C\x0E-\x1D\x1F]', '', cleaned)

    blocks: list[dict[str, Any]] = []
    current_table: list[list[dict[str, Any]]] = []
    current_row: list[dict[str, Any]] = []
    buf: list[str] = []

    def _flush_table() -> None:
        nonlocal current_table, current_row
        if current_row:
            current_table.append(current_row)
            current_row = []
        if current_table:
            if current_table[0]:
                for cell in current_table[0]:
                    cell['header'] = True
            blocks.append({'kind': 'table', 'rows': current_table[:MAX_DOCX_TABLE_ROWS]})
            current_table = []

    def _flush_para() -> None:
        text = ''.join(buf).strip()
        buf.clear()
        if not text:
            return
        blocks.append({'kind': 'paragraph', 'text': text, 'runs': [], 'list_item': False})

    for ch in cleaned:
        if ch == '\x1E':
            if buf:
                cell_text = ''.join(buf).strip()
                buf.clear()
                if cell_text:
                    current_row.append({
                        'text': cell_text, 'colspan': 1, 'rowspan': 1,
                        'vmerge_continue': False, 'header': False,
                    })
            if current_row:
                current_table.append(current_row)
                current_row = []
        elif ch == '\x07':
            cell_text = ''.join(buf).strip()
            buf.clear()
            if cell_text == '' and current_row:
                # End-of-row marker (\x07 right after last cell's \x07)
                current_table.append(current_row)
                current_row = []
            else:
                current_row.append({
                    'text': cell_text,
                    'colspan': 1,
                    'rowspan': 1,
                    'vmerge_continue': False,
                    'header': False,
                })
        elif ch == '\r':
            if current_row:
                # Line break inside a table cell
                if buf and buf[-1] != '\n':
                    buf.append('\n')
            else:
                if current_table:
                    _flush_table()
                _flush_para()
        else:
            if current_table and not current_row and not buf:
                # Wait until we know whether this text starts a new row or leaves the table
                pass
            buf.append(ch)

    if current_row or current_table:
        _flush_table()
    _flush_para()
    truncated_blocks, truncated, _err = _truncate_blocks(blocks, max_chars)
    return truncated_blocks, truncated


def _extract_ole2_doc_blocks(raw: bytes, max_chars: int) -> tuple[list[dict[str, Any]], bool, str]:
    try:
        ole = _Ole2CompoundFile(raw)
    except Exception as exc:
        return [], False, f'读取旧版 .doc 复合文档失败: {exc}'

    word_stream = ole.read_stream('WordDocument')
    if not word_stream or len(word_stream) < 64:
        return [], False, '该文件不是有效的 Word (.doc) 文档（缺少 WordDocument 数据流）'

    w_ident = struct.unpack_from('<H', word_stream, 0)[0]
    flags = struct.unpack_from('<H', word_stream, 0x000A)[0]
    if flags & 0x0100:
        return [], False, '该 .doc 文档已加密/受密码保护，请先解除密码或另存为 .docx 后再读取'

    if w_ident == 0xA5EC:
        table_name = '1Table' if (flags & 0x0200) else '0Table'
        table_stream = ole.read_stream(table_name)
        if not table_stream:
            return [], False, f'该 .doc 文档缺少 {table_name} 索引流，无法解析'

        # Parse dynamic FIB sections: FibBase(32) + csw + FibRgW + cslw + FibRgLw + cbRgFcLcb + FibRgFcLcb
        try:
            pos = 32
            csw = struct.unpack_from('<H', word_stream, pos)[0]
            pos += 2 + csw * 2
            cslw = struct.unpack_from('<H', word_stream, pos)[0]
            fib_rglw_start = pos + 2
            ccp_text = struct.unpack_from('<I', word_stream, fib_rglw_start + 12)[0]
            pos = fib_rglw_start + cslw * 4
            cb_rg_fclcb = struct.unpack_from('<H', word_stream, pos)[0]
            fclcb_start = pos + 2
            if cb_rg_fclcb <= 33 or fclcb_start + 34 * 8 > len(word_stream):
                raise ValueError('FIB FibRgFcLcb 过短')
            fc_clx, lcb_clx = struct.unpack_from('<II', word_stream, fclcb_start + 33 * 8)
        except Exception as exc:
            return [], False, f'解析 .doc 文件头失败: {exc}'

        if lcb_clx == 0 or fc_clx + lcb_clx > len(table_stream):
            return [], False, '该 .doc 文档的文本分段表 (Clx) 异常，建议用 Word/WPS 另存为 .docx 后重试'

        clx = table_stream[fc_clx:fc_clx + lcb_clx]
        cpos = 0
        while cpos < len(clx) and clx[cpos] == 0x01:
            if cpos + 3 > len(clx):
                break
            cb_grpprl = struct.unpack_from('<H', clx, cpos + 1)[0]
            cpos += 3 + cb_grpprl

        if cpos >= len(clx) or clx[cpos] != 0x02 or cpos + 5 > len(clx):
            return [], False, '该 .doc 文档未找到有效文本表 (Pcdt)，建议另存为 .docx 后重试'

        pcdt_len = struct.unpack_from('<I', clx, cpos + 1)[0]
        plc_start = cpos + 5
        plc_end = min(len(clx), plc_start + pcdt_len)
        plc = clx[plc_start:plc_end]
        if len(plc) < 16:
            return [], False, '该 .doc 文档内容为空'

        piece_count = (len(plc) - 4) // 12
        cps = struct.unpack_from(f'<{piece_count + 1}I', plc, 0)
        pcd_base = (piece_count + 1) * 4

        pieces: list[str] = []
        collected = 0
        char_cap = max_chars + 16_000
        for idx in range(piece_count):
            cp_start = cps[idx]
            cp_end = cps[idx + 1]
            if cp_end <= cp_start:
                continue
            if ccp_text > 0 and cp_start >= ccp_text:
                break
            if ccp_text > 0 and cp_end > ccp_text:
                cp_end = ccp_text
            char_len = cp_end - cp_start
            pcd_off = pcd_base + idx * 8
            if pcd_off + 8 > len(plc):
                break
            fc_val = struct.unpack_from('<I', plc, pcd_off + 2)[0]
            is_compressed = bool(fc_val & 0x40000000)
            fc_raw = fc_val & 0x3FFFFFFF
            if is_compressed:
                byte_off = fc_raw // 2
                chunk = word_stream[byte_off:byte_off + char_len]
                piece_text = chunk.decode('cp1252', errors='ignore')
            else:
                byte_off = fc_raw
                chunk = word_stream[byte_off:byte_off + char_len * 2]
                piece_text = chunk.decode('utf-16le', errors='ignore')
            pieces.append(piece_text)
            collected += len(piece_text)
            if collected >= char_cap:
                break

        full_text = ''.join(pieces)
        blocks, truncated = _text_with_table_markers_to_blocks(full_text, max_chars)
        if blocks:
            return blocks, truncated, ''
        return [], False, '该 .doc 文档中未提取到可显示的文本内容'

    return [], False, '暂不支持 Word 95 及更早的极旧版 .doc 格式，请用 Word/WPS 另存为 .docx 后重试'


def _truncate_blocks(blocks: list[dict[str, Any]], max_chars: int) -> tuple[list[dict[str, Any]], bool, str]:
    out: list[dict[str, Any]] = []
    total = 0
    truncated = False
    for blk in blocks:
        kind = blk.get('kind')
        if kind in ('heading', 'paragraph'):
            txt = str(blk.get('text') or '')
            if total + len(txt) + 2 > max_chars:
                rem = max(0, max_chars - total)
                if rem > 32:
                    copy_blk = dict(blk, text=txt[:rem])
                    if 'runs' in copy_blk:
                        copy_blk['runs'] = []
                    out.append(copy_blk)
                truncated = True
                break
            out.append(blk)
            total += len(txt) + 2
        elif kind == 'table':
            rows = blk.get('rows') or []
            kept_rows = []
            for row in rows:
                rc = sum(len(str(c.get('text', ''))) + 3 for c in row)
                if total + rc > max_chars and (out or kept_rows):
                    truncated = True
                    break
                kept_rows.append(row)
                total += rc
            if kept_rows:
                out.append({'kind': 'table', 'rows': kept_rows})
            if truncated:
                break
    return out, truncated, ''


def _blocks_to_markdown_and_plain(title: str, blocks: list[dict[str, Any]], truncated: bool) -> tuple[str, str]:
    md_lines: list[str] = [f'# Word 文档: {title}']
    plain_lines: list[str] = []
    table_idx = 0
    for blk in blocks:
        kind = blk.get('kind')
        if kind == 'heading':
            lvl = max(1, min(6, int(blk.get('level') or 1)))
            txt = str(blk.get('text') or '').strip()
            if txt:
                md_lines.append(f'{"#" * lvl} {txt}')
                plain_lines.append(txt)
        elif kind == 'paragraph':
            txt = str(blk.get('text') or '').strip()
            if txt:
                prefix = '- ' if blk.get('list_item') else ''
                md_lines.append(f'{prefix}{txt}')
                plain_lines.append(txt)
        elif kind == 'table':
            rows = blk.get('rows') or []
            if not rows:
                continue
            table_idx += 1
            md_lines.append(f'\n## 表格 {table_idx}')
            for r_idx, row in enumerate(rows):
                # Expand only visible non-duplicate columns cleanly for Markdown
                cells = []
                for c in row:
                    if c.get('vmerge_continue'):
                        cells.append('')
                    else:
                        cells.append(_clean_cell(c.get('text', '')))
                md_lines.append('| ' + ' | '.join(cells) + ' |')
                plain_lines.append('\t'.join(str(c.get('text', '')).replace('\n', ' ').strip() for c in row if not c.get('vmerge_continue')))
                if r_idx == 0 and cells:
                    md_lines.append('| ' + ' | '.join('---' for _ in cells) + ' |')
    if truncated:
        md_lines.append('\n> （文档提取内容已达上限，后续内容已截断）')
    return '\n'.join(md_lines), '\n'.join(plain_lines).strip()


def extract_word_blocks(
    path: str,
    *,
    max_file_size: int = MAX_DOCUMENT_FILE_SIZE,
    max_chars: int = MAX_DOCUMENT_TEXT_CHARS,
) -> dict[str, Any]:
    """Extract ordered, structure-preserving Word blocks from .docx or .doc."""
    ext = os.path.splitext(str(path or ''))[1].lower()
    if ext not in ('.docx', '.doc'):
        return {'ok': False, 'error': f'不支持的 Word 格式: {ext or "未知"}', 'blocks': [], 'markdown': '', 'plain_text': ''}
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        return {'ok': False, 'error': f'无法访问文件: {type(exc).__name__}', 'blocks': [], 'markdown': '', 'plain_text': ''}
    if size <= 0:
        return {'ok': False, 'error': 'Word 文档为空文件', 'blocks': [], 'markdown': '', 'plain_text': ''}
    if size > max_file_size:
        limit_mb = max(1, max_file_size // (1024 * 1024))
        return {'ok': False, 'error': f'文档超过 {limit_mb} MB 读取上限，拒绝读取', 'blocks': [], 'markdown': '', 'plain_text': ''}

    eff_max_chars = max(1000, int(max_chars))
    detected_fmt = ext.lstrip('.')
    if ext == '.docx':
        blocks, truncated, error = _extract_docx_blocks(path, eff_max_chars)
    else:
        try:
            with open(path, 'rb') as stream:
                raw = stream.read(max_file_size + 1)
        except OSError as exc:
            return {'ok': False, 'error': f'读取文件失败: {type(exc).__name__}', 'blocks': [], 'markdown': '', 'plain_text': ''}
        if raw.startswith(_ZIP_MAGIC):
            detected_fmt = 'doc-docx'
            blocks, truncated, error = _extract_docx_blocks(path, eff_max_chars)
        elif raw.lstrip().startswith(b'{\\rtf'):
            detected_fmt = 'doc-rtf'
            blocks, truncated, error = _extract_rtf_blocks(raw, eff_max_chars)
        elif raw.startswith(_OLE2_MAGIC):
            detected_fmt = 'doc'
            blocks, truncated, error = _extract_ole2_doc_blocks(raw, eff_max_chars)
        else:
            head_low = raw[:4096].lower()
            if b'mime-version:' in head_low and b'multipart' in head_low:
                detected_fmt = 'doc-mhtml'
                try:
                    msg = email.message_from_bytes(raw)
                    html_part = ''
                    for part in msg.walk():
                        if part.get_content_type() == 'text/html':
                            payload = part.get_payload(decode=True) or b''
                            html_part = _decode_bytes_smart(payload, part.get_content_charset() or '')
                            break
                    if html_part:
                        blocks, truncated, error = _extract_html_blocks(html_part, eff_max_chars)
                    else:
                        blocks, truncated, error = [], False, '该 MHTML 格式 .doc 未包含可读取的 HTML 正文'
                except Exception as exc:
                    blocks, truncated, error = [], False, f'解析 MHTML 格式 .doc 失败: {type(exc).__name__}'
            elif b'<w:worddocument' in head_low or (b'<?xml' in head_low and b':worddocument' in head_low):
                detected_fmt = 'doc-xml'
                blocks, truncated, error = _extract_wordml_blocks(raw, eff_max_chars)
            elif b'<html' in head_low or b'<!doctype' in head_low or b'<body' in head_low or b'<table' in head_low:
                detected_fmt = 'doc-html'
                blocks, truncated, error = _extract_html_blocks(_decode_bytes_smart(raw), eff_max_chars)
            else:
                # Fallback: plain text misnamed as .doc?
                from tools.text_file_codec import decode_text_bytes
                dec = decode_text_bytes(raw, filename=os.path.basename(path), max_size=max_file_size)
                if dec.get('ok') and not dec.get('binary'):
                    detected_fmt = 'doc-text'
                    blocks, truncated = _text_with_table_markers_to_blocks(str(dec.get('text') or ''), eff_max_chars)
                    error = ''
                else:
                    blocks, truncated, error = [], False, '无法识别该 .doc 文件格式（可能损坏或受 DRM 加密），请用 Word/WPS 另存为 .docx 后重试'

    if error:
        return {'ok': False, 'error': error, 'blocks': [], 'markdown': '', 'plain_text': '', 'format': detected_fmt}

    md_text, plain_text = _blocks_to_markdown_and_plain(os.path.basename(path), blocks, truncated)
    return {
        'ok': True,
        'format': detected_fmt,
        'blocks': blocks,
        'markdown': md_text,
        'plain_text': plain_text,
        'truncated': bool(truncated),
        'error': '',
    }


def _read_docx(path: str, max_chars: int, max_file_size: int = MAX_DOCUMENT_FILE_SIZE) -> tuple[str, bool, str]:
    res = extract_word_blocks(path, max_file_size=max_file_size, max_chars=max_chars)
    if not res.get('ok'):
        return '', False, str(res.get('error') or '读取 Word (.docx) 失败')
    return str(res.get('markdown') or ''), bool(res.get('truncated')), ''


def _read_doc(path: str, max_chars: int, max_file_size: int = MAX_DOCUMENT_FILE_SIZE) -> tuple[str, bool, str]:
    res = extract_word_blocks(path, max_file_size=max_file_size, max_chars=max_chars)
    if not res.get('ok'):
        return '', False, str(res.get('error') or '读取 Word (.doc) 失败')
    return str(res.get('markdown') or ''), bool(res.get('truncated')), ''


def _read_pptx(path: str, max_chars: int) -> tuple[str, bool, str]:
    try:
        from pptx import Presentation
    except ImportError:
        return '', False, '当前环境未安装 python-pptx，暂不支持读取 .pptx 文件'
    try:
        prs = Presentation(path)
        lines: list[str] = [f'# PPT 演示文稿: {os.path.basename(path)}（共 {len(prs.slides)} 页）']
        total_chars = len(lines[0])
        truncated = False
        for idx, slide in enumerate(prs.slides, 1):
            slide_header = f'\n## Slide {idx}'
            lines.append(slide_header)
            total_chars += len(slide_header) + 1
            for shape in slide.shapes:
                if getattr(shape, 'has_text_frame', False):
                    text = str(shape.text_frame.text or '').strip()
                    if text:
                        if total_chars + len(text) + 1 > max_chars:
                            lines.append('> （文档提取内容已达字符上限，后续已截断）')
                            truncated = True
                            break
                        lines.append(text)
                        total_chars += len(text) + 1
                elif getattr(shape, 'has_table', False):
                    for row in shape.table.rows[:MAX_DOCX_TABLE_ROWS]:
                        cells = [_clean_cell(c.text) for c in row.cells[:MAX_EXCEL_COLS_PER_ROW]]
                        row_line = '| ' + ' | '.join(cells) + ' |'
                        if total_chars + len(row_line) + 1 > max_chars:
                            truncated = True
                            break
                        lines.append(row_line)
                        total_chars += len(row_line) + 1
            if truncated:
                break
        return '\n'.join(lines), truncated, ''
    except Exception as exc:
        return '', False, f'读取 PPT (.pptx) 失败: {type(exc).__name__}'


def _read_pdf(path: str, max_chars: int) -> tuple[str, bool, str]:
    try:
        from pypdf import PdfReader
    except ImportError:
        return '', False, '当前环境未安装 pypdf，暂不支持读取 .pdf 文件'
    try:
        reader = PdfReader(path)
        total_pages = len(reader.pages)
        lines: list[str] = [f'# PDF 文档: {os.path.basename(path)}（共 {total_pages} 页）']
        total_chars = len(lines[0])
        truncated = False
        for idx, page in enumerate(reader.pages, 1):
            if idx > MAX_PDF_PAGES:
                lines.append(f'\n> （PDF 共 {total_pages} 页，仅展示前 {MAX_PDF_PAGES} 页）')
                truncated = True
                break
            text = str(page.extract_text() or '').strip()
            if not text:
                continue
            block = f'\n## 第 {idx} 页\n{text}'
            if total_chars + len(block) > max_chars:
                remaining = max(0, max_chars - total_chars)
                if remaining > 64:
                    lines.append(block[:remaining])
                lines.append('\n> （文档提取内容已达字符上限，后续已截断）')
                truncated = True
                break
            lines.append(block)
            total_chars += len(block)
        return '\n'.join(lines), truncated, ''
    except Exception as exc:
        return '', False, f'读取 PDF 失败: {type(exc).__name__}'


def read_document_file(
    path: str,
    *,
    max_file_size: int = MAX_DOCUMENT_FILE_SIZE,
    max_chars: int = MAX_DOCUMENT_TEXT_CHARS,
) -> dict[str, Any]:
    """Extract bounded plain/Markdown text from an Office or PDF document."""
    ext = os.path.splitext(str(path or ''))[1].lower()
    if ext not in DOCUMENT_EXTENSIONS:
        return {'ok': False, 'error': f'不支持的文档格式: {ext or "未知"}', 'content': ''}
    try:
        st = os.stat(path)
        size = int(st.st_size)
        mtime_ns = int(st.st_mtime_ns)
        real_path = os.path.realpath(path)
    except OSError as exc:
        return {'ok': False, 'error': f'无法访问文件: {type(exc).__name__}', 'content': ''}
    if size <= 0:
        return {'ok': False, 'error': '文档为空文件', 'content': ''}
    if size > max_file_size:
        limit_mb = max(1, max_file_size // (1024 * 1024))
        return {'ok': False, 'error': f'文档超过 {limit_mb} MB 读取上限，拒绝读取', 'content': ''}

    eff_max_chars = max(1000, int(max_chars))
    cache_key = (real_path, mtime_ns, size, int(max_file_size), eff_max_chars)
    with _DOC_CACHE_LOCK:
        cached = _DOC_CACHE.get(cache_key)
        if cached is not None:
            _DOC_CACHE.move_to_end(cache_key)
            return dict(cached)

    digest = hashlib.sha256()
    try:
        with open(path, 'rb') as stream:
            for chunk in iter(lambda: stream.read(128 * 1024), b''):
                digest.update(chunk)
    except OSError as exc:
        return {'ok': False, 'error': f'读取文档失败: {type(exc).__name__}', 'content': ''}

    readers = {
        '.xlsx': _read_xlsx,
        '.xlsm': _read_xlsx,
        '.xls': _read_xls,
        '.docx': lambda p, mc: _read_docx(p, mc, max_file_size=max_file_size),
        '.doc': lambda p, mc: _read_doc(p, mc, max_file_size=max_file_size),
        '.pptx': _read_pptx,
        '.pdf': _read_pdf,
    }
    text, truncated, error = readers[ext](path, eff_max_chars)
    if error:
        return {'ok': False, 'error': error, 'content': ''}
    result = {
        'ok': True,
        'content': text,
        'size': size,
        'sha256': digest.hexdigest(),
        'format': ext.lstrip('.'),
        'truncated': bool(truncated),
        'error': '',
    }
    with _DOC_CACHE_LOCK:
        _DOC_CACHE[cache_key] = dict(result)
        _DOC_CACHE.move_to_end(cache_key)
        while len(_DOC_CACHE) > _DOC_CACHE_SLOTS:
            _DOC_CACHE.popitem(last=False)
    return result


__all__ = [
    'DOCUMENT_EXTENSIONS',
    'MAX_DOCUMENT_FILE_SIZE',
    'MAX_DOCUMENT_TEXT_CHARS',
    'OFFICE_GUARANTEED_EXTENSIONS',
    'clear_document_cache',
    'extract_word_blocks',
    'is_document_file',
    'read_document_file',
]
