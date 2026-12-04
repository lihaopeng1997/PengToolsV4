# -*- coding: utf-8 -*-
"""Bounded, pure-Python text extraction for Office and PDF documents.

Supports .xlsx/.xlsm (openpyxl), .xls (xlrd), .docx (python-docx), and
optionally .pptx/.pdf when the corresponding library is installed.
Never imports Qt or UI modules. Enforces strict size, sheet, row, column,
and output-character limits so large spreadsheets cannot freeze or OOM.
"""

from __future__ import annotations

from collections import OrderedDict
import hashlib
import os
import threading
from typing import Any

DOCUMENT_EXTENSIONS = frozenset({'.xlsx', '.xlsm', '.xls', '.docx', '.pptx', '.pdf'})
OFFICE_GUARANTEED_EXTENSIONS = frozenset({'.xlsx', '.xlsm', '.xls', '.docx'})

MAX_DOCUMENT_FILE_SIZE = 10 * 1024 * 1024  # 10 MB binary cap
MAX_DOCUMENT_TEXT_CHARS = 200_000
MAX_EXCEL_SHEETS = 20
MAX_EXCEL_ROWS_PER_SHEET = 400
MAX_EXCEL_COLS_PER_ROW = 40
MAX_CELL_TEXT_CHARS = 300
MAX_DOCX_PARAGRAPHS = 2000
MAX_DOCX_TABLES = 60
MAX_DOCX_TABLE_ROWS = 200
MAX_PDF_PAGES = 60

_DOC_CACHE_SLOTS = 8
_DOC_CACHE_LOCK = threading.Lock()
_DOC_CACHE: OrderedDict[tuple[str, int, int, int, int], dict[str, Any]] = OrderedDict()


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


def _read_docx(path: str, max_chars: int) -> tuple[str, bool, str]:
    try:
        import docx
    except ImportError:
        return '', False, '当前环境未安装 python-docx，无法读取 .docx 文件'
    try:
        document = docx.Document(path)
        lines: list[str] = [f'# Word 文档: {os.path.basename(path)}']
        total_chars = len(lines[0])
        truncated = False
        para_count = 0
        table_count = 0
        for kind, block in _iter_docx_blocks(document):
            if kind == 'paragraph':
                text = str(getattr(block, 'text', '') or '').strip()
                if not text:
                    continue
                para_count += 1
                if para_count > MAX_DOCX_PARAGRAPHS:
                    lines.append(f'\n> （段落超过 {MAX_DOCX_PARAGRAPHS} 段，后续段落已截断）')
                    truncated = True
                    break
                style_name = str(getattr(getattr(block, 'style', None), 'name', '') or '').lower()
                prefix = ''
                if style_name.startswith('heading 1'):
                    prefix = '# '
                elif style_name.startswith('heading 2'):
                    prefix = '## '
                elif style_name.startswith('heading 3'):
                    prefix = '### '
                line = prefix + text
                if total_chars + len(line) + 1 > max_chars:
                    lines.append('\n> （文档提取内容已达字符上限，后续已截断）')
                    truncated = True
                    break
                lines.append(line)
                total_chars += len(line) + 1
            elif kind == 'table':
                table_count += 1
                if table_count > MAX_DOCX_TABLES:
                    lines.append(f'\n> （仅展示前 {MAX_DOCX_TABLES} 个表格，其余已省略）')
                    truncated = True
                    break
                header = f'\n## 表格 {table_count}'
                if total_chars + len(header) + 1 > max_chars:
                    lines.append('\n> （文档提取内容已达字符上限，后续已截断）')
                    truncated = True
                    break
                lines.append(header)
                total_chars += len(header) + 1
                for r_idx, row in enumerate(block.rows):
                    if r_idx >= MAX_DOCX_TABLE_ROWS:
                        lines.append(f'> （表格 {table_count} 仅展示前 {MAX_DOCX_TABLE_ROWS} 行）')
                        truncated = True
                        break
                    cells = [_clean_cell(cell.text) for cell in row.cells[:MAX_EXCEL_COLS_PER_ROW]]
                    row_line = '| ' + ' | '.join(cells) + ' |'
                    if total_chars + len(row_line) + 1 > max_chars:
                        lines.append('> （文档提取内容已达字符上限，后续已截断）')
                        truncated = True
                        break
                    lines.append(row_line)
                    total_chars += len(row_line) + 1
                    if r_idx == 0 and cells:
                        sep = '| ' + ' | '.join('---' for _ in cells) + ' |'
                        lines.append(sep)
                        total_chars += len(sep) + 1
                if truncated:
                    break
        return '\n'.join(lines), truncated, ''
    except Exception as exc:
        return '', False, f'读取 Word (.docx) 失败: {type(exc).__name__}'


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
        '.docx': _read_docx,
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
    'is_document_file',
    'read_document_file',
]
