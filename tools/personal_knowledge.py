# -*- coding: utf-8 -*-
import csv
import datetime
import html
from html.parser import HTMLParser
import hashlib
import io
import json
import os
import re
import sys
import uuid
import zipfile

from docx import Document

from config import PRIVATE_KNOWLEDGE_FILE, ensure_config_dir


CATEGORIES = {
    'all': '全部内容',
    'auto_business': '车险业务',
    'interface': '接口与联调',
    'database': '数据库资料',
    'server': '服务器与日志',
    'access': '账号与访问',
    'sql_code': 'SQL 与代码',
    'learning': '学习笔记',
    'other': '其他',
}

CATEGORY_KEYWORDS = {
    'auto_business': ('车险', '投保', '保单', '保费', '险种', '承保', '批改', '理赔', '车辆', 'vin', '车架号'),
    'interface': ('接口', 'http://', 'https://', 'url', 'api', '网关', 'gateway', 'esb', 'nacos', '联调', 'curl'),
    'database': ('jdbc:', 'oracle', '数据库', 'service_name', 'sid', 'tnsnames', 'rac', '查询库', '模拟库', '生产库'),
    'server': ('服务器', '日志', 'weblogic', 'applog', '/home/', 'linux', 'docker', 'kubernetes', '主机', '目录', '路径'),
    'access': ('vpn', '堡垒机', '安全传输', '登录人', '远程设备', '账号', '用户名', '密码'),
    'sql_code': ('select ', 'insert ', 'update ', 'delete ', 'create ', 'alter ', ' from ', ' where ', 'java', 'xml', '代码'),
    'learning': ('学习', '笔记', '说明', '流程', '步骤', '问题', '解决', '注意', '命令', '日报'),
}

SENSITIVE_PATTERN = re.compile(
    r'(?i)密码|password|passwd|pwd|vpn|堡垒机|jdbc:oracle|username|用户名|账号'
)
WORKBOOK_MASK = '••••••'
_SENSITIVE_COLUMN = re.compile(
    r'token|secret|authorization|api[\s_-]*key|private[\s_-]*key|credential|jwt|口令|令牌|密钥|凭证', re.I
)
_SENSITIVE_ASSIGNMENT = re.compile(rf'''(?:{_SENSITIVE_COLUMN.pattern})['"]?\s*[:=：]''', re.I)


def plaintext_workbook_rows(entry):
    """Return raw workbook rows normalized as strings (used by UI and plaintext search)."""
    rows = entry.get('rows') or []
    return [['' if value is None else str(value) for value in (row or [])] for row in rows]


def workbook_sensitive_columns(entry):
    """从有效表头、历史表头和首个非空行识别敏感列。"""
    rows = entry.get('rows') or []
    headers = set(entry.get('header_rows') or [])
    header_idx = workbook_header_row_index(entry)
    if header_idx is not None:
        headers.add(header_idx)
    first = next((index for index, row in enumerate(rows) if any(row)), None)
    if first is not None:
        headers.add(first)
    return {
        column
        for index in headers if isinstance(index, int) and 0 <= index < len(rows)
        for column, value in enumerate(rows[index])
        if SENSITIVE_PATTERN.search(_cell_text(value)) or _SENSITIVE_COLUMN.search(_cell_text(value))
    }


def workbook_display_value(text, column, sensitive_columns, *, header=False):
    if not text:
        return text
    if header and (SENSITIVE_PATTERN.fullmatch(text.strip()) or _SENSITIVE_COLUMN.fullmatch(text.strip())):
        return text
    if column in sensitive_columns or SENSITIVE_PATTERN.search(text) or _SENSITIVE_ASSIGNMENT.search(text):
        return WORKBOOK_MASK
    return text


def masked_workbook_rows(entry):
    """Project stored rows with sensitive cells masked (used for export confirmation checks)."""
    columns = workbook_sensitive_columns(entry)
    return [
        [workbook_display_value(_cell_text(value), column, columns)
         for column, value in enumerate(row)]
        for row in entry.get('rows') or []
    ]


def workbook_group(entry):
    """Sheets from one workbook import share their source and creation timestamp."""
    source, created = entry.get('source'), entry.get('created_at')
    if not source or not created:
        return (entry.get('id'),)
    return source, created, bool(entry.get('builtin') or entry.get('builtin_source'))


def workbook_display_name(entry) -> str:
    """Display title for an aggregated workbook in the left list."""
    source = str(entry.get('source') or '').strip()
    if source:
        stem = os.path.splitext(os.path.basename(source))[0]
        if stem:
            return stem
    title = str(entry.get('title') or '未命名')
    return title.split(' · ', 1)[0].strip() or title


def _resource_path(filename):
    base = getattr(sys, '_MEIPASS', os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.path.join(base, 'resources', filename)


def read_text_file(path):
    with open(path, 'rb') as stream:
        data = stream.read()
    for encoding in ('utf-8-sig', 'utf-8', 'gb18030'):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode('utf-8', errors='replace')


def extract_document_text(path):
    extension = os.path.splitext(path)[1].lower()
    if extension in ('.docx', '.doc'):
        from tools.document_reader import extract_word_blocks
        res = extract_word_blocks(path)
        if not res.get('ok'):
            raise ValueError(str(res.get('error') or '无法读取 Word 文档'))
        return str(res.get('plain_text') or res.get('markdown') or '')
    if extension in ('.xlsx', '.xlsm'):
        return extract_workbook_text(path)
    if extension == '.xls':
        entries = extract_xls_entries(path)
        return '\n\n================================================================\n\n'.join(
            f"Excel: {e['source']}\nSheet: {e['sheet_name']}\n"
            + '\n'.join('\t'.join(row) for row in e['rows'])
            for e in entries
        )
    if extension in ('.txt', '.md', '.log', '.sql', '.json', '.xml', '.yaml', '.yml', '.csv'):
        return read_text_file(path)
    raise ValueError('暂不支持该文档格式')


def file_type_for_path(path):
    extension = os.path.splitext(str(path or ''))[1].lower()
    return {
        '.xlsx': 'EXCEL', '.xlsm': 'EXCEL', '.xls': 'EXCEL',
        '.docx': 'WORD', '.doc': 'WORD',
        '.txt': 'TXT', '.md': 'MARKDOWN',
        '.sql': 'SQL', '.json': 'JSON', '.xml': 'XML', '.yaml': 'YAML',
        '.yml': 'YAML', '.csv': 'CSV', '.log': 'LOG',
    }.get(extension, extension.lstrip('.').upper() or '文本')


_WORD_HTML_STYLE = (
    '<style>'
    'body { font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif; font-size: 13px; line-height: 1.72; color: #1E2433; }'
    'h1 { font-size: 19px; font-weight: 700; color: #1A1F36; margin: 14px 0 8px 0; border-bottom: 1px solid #E5E7F0; padding-bottom: 4px; }'
    'h2 { font-size: 16px; font-weight: 700; color: #242B42; margin: 12px 0 6px 0; }'
    'h3 { font-size: 14px; font-weight: 600; color: #36415C; margin: 10px 0 4px 0; }'
    'h4 { font-size: 13px; font-weight: 600; color: #4A5568; margin: 8px 0 4px 0; }'
    'p { margin: 4px 0 6px 0; }'
    'p.word-li { margin: 2px 0 4px 16px; }'
    'table { border-collapse: collapse; margin: 8px 0 12px 0; width: 100%; }'
    'th { background-color: #F3F1FC; color: #2B2F44; font-weight: 600; border: 1px solid #D9DDF0; padding: 6px 8px; text-align: left; }'
    'td { border: 1px solid #E2E6F2; padding: 5px 8px; vertical-align: top; }'
    '</style>'
)


def _word_blocks_to_html(blocks: list[dict]) -> str:
    parts: list[str] = [_WORD_HTML_STYLE]
    for blk in blocks:
        kind = blk.get('kind')
        if kind == 'heading':
            lvl = max(1, min(4, int(blk.get('level') or 1)))
            parts.append(f'<h{lvl}>{html.escape(str(blk.get("text") or ""))}</h{lvl}>')
        elif kind == 'paragraph':
            runs = blk.get('runs') or []
            if runs:
                inner_parts = []
                for run in runs:
                    escaped = html.escape(str(run.get('text') or '')).replace('\n', '<br/>')
                    if run.get('bold'):
                        escaped = f'<strong>{escaped}</strong>'
                    if run.get('italic'):
                        escaped = f'<em>{escaped}</em>'
                    inner_parts.append(escaped)
                inner = ''.join(inner_parts)
            else:
                inner = html.escape(str(blk.get('text') or '')).replace('\n', '<br/>')
            if blk.get('list_item'):
                parts.append(f'<p class="word-li">• {inner}</p>')
            else:
                parts.append(f'<p>{inner}</p>')
        elif kind == 'table':
            rows = blk.get('rows') or []
            if not rows:
                continue
            row_html = []
            for r_idx, row in enumerate(rows):
                cell_html = []
                for cell in row:
                    if cell.get('vmerge_continue'):
                        continue
                    tag = 'th' if (r_idx == 0 or cell.get('header')) else 'td'
                    attrs = ''
                    cspan = int(cell.get('colspan') or 1)
                    rspan = int(cell.get('rowspan') or 1)
                    if cspan > 1:
                        attrs += f' colspan="{cspan}"'
                    if rspan > 1:
                        attrs += f' rowspan="{rspan}"'
                    text = html.escape(str(cell.get('text') or '')).replace('\n', '<br/>')
                    cell_html.append(f'<{tag}{attrs}>{text}</{tag}>')
                if cell_html:
                    row_html.append('<tr>' + ''.join(cell_html) + '</tr>')
            if row_html:
                parts.append('<table>' + ''.join(row_html) + '</table>')
    return ''.join(parts)


def extract_word_entry(path, builtin=False, source=None):
    """Extract ordered, structure-preserving Word entry (.docx or .doc)."""
    from tools.document_reader import extract_word_blocks
    res = extract_word_blocks(path)
    if not res.get('ok'):
        raise ValueError(str(res.get('error') or '无法读取 Word 文档'))
    blocks = res.get('blocks') or []
    content = str(res.get('plain_text') or '').strip()
    document_html = _word_blocks_to_html(blocks)
    category = classify_content(content)
    now = datetime.datetime.now().isoformat(timespec='seconds')
    source_name = source or os.path.basename(path)
    digest = hashlib.sha256((source_name + content).encode('utf-8')).hexdigest()[:20]
    ext = os.path.splitext(source_name)[1].lower()
    tag_label = 'Word 文档 (.doc)' if ext == '.doc' else 'Word 文档'
    entry = {
        'id': f'seed-word-{digest}' if builtin else uuid.uuid4().hex,
        'title': os.path.splitext(source_name)[0], 'category': category,
        'content_type': 'word_document', 'file_type': 'WORD',
        'content': content, 'document_html': document_html, 'tags': tag_label,
        'source': source_name, 'builtin': bool(builtin),
        'sensitive': bool(SENSITIVE_PATTERN.search(content)),
        'created_at': now, 'updated_at': now,
    }
    if not builtin and path:
        entry['source_path'] = os.path.abspath(str(path))
    return entry


def detect_workbook_header_row(rows: list[list[str]], merged_row_spans: dict[int, int] | None = None) -> int:
    """Smartly pick the real column-header row, avoiding wide merged banner title rows."""
    if not rows:
        return 0
    col_count = max((len(r) for r in rows[:20]), default=0)
    merged_row_spans = merged_row_spans or {}
    scan_limit = min(8, len(rows))
    first_nonempty = next((i for i in range(scan_limit) if any(str(c).strip() for c in rows[i])), 0)
    if col_count < 3 or first_nonempty + 1 >= len(rows):
        return first_nonempty

    def _nonempty_count(idx: int) -> int:
        return sum(1 for c in rows[idx] if str(c).strip())

    # If the first non-empty row looks like a single banner title (merged wide or 1 cell in a 3+ col sheet),
    # prefer the next row that has multiple populated header cells.
    first_cnt = _nonempty_count(first_nonempty)
    first_span = merged_row_spans.get(first_nonempty, 1)
    is_banner = (first_cnt <= 1) or (first_span >= max(2, col_count // 2) and first_cnt <= 2)
    if is_banner:
        for cand in range(first_nonempty + 1, min(first_nonempty + 4, len(rows))):
            if _nonempty_count(cand) >= max(2, min(3, col_count)):
                return cand
    return first_nonempty


def workbook_header_row_index(entry: dict) -> int | None:
    """Return 0-based header row index for a workbook_sheet, or None for headerless mode."""
    rows = entry.get('rows') or []
    if not rows:
        return None
    if 'header_row_index' in entry:
        raw = entry.get('header_row_index')
        if raw is None:
            return None
        try:
            idx = int(raw)
        except (TypeError, ValueError):
            return 0
        if idx < 0:
            return None
        return min(idx, len(rows) - 1)
    return 0


def extract_xls_entries(path, builtin=False, source=None):
    """Extract legacy Excel (.xls) sheets as structured workbook_sheet entries."""
    try:
        import xlrd
    except ImportError as exc:
        raise ValueError('当前环境未安装 xlrd，无法导入 .xls 文件') from exc
    book = xlrd.open_workbook(path)
    now = datetime.datetime.now().isoformat(timespec='seconds')
    source_name = source or os.path.basename(path)
    entries = []
    for sheet_idx in range(book.nsheets):
        sheet = book.sheet_by_index(sheet_idx)
        rows = []
        max_column = 0
        truncated_rows = False
        for r in range(sheet.nrows):
            vals = [_cell_text(sheet.cell_value(r, c)) for c in range(sheet.ncols)]
            while vals and not vals[-1]:
                vals.pop()
            if not vals:
                continue
            if len(rows) >= MAX_LARGE_WORKBOOK_ROWS:
                truncated_rows = True
                break
            max_column = max(max_column, len(vals))
            rows.append(vals)
        if not rows:
            continue
        for r in rows:
            if len(r) < max_column:
                r.extend([''] * (max_column - len(r)))
        header_idx = detect_workbook_header_row(rows)
        searchable = '\n'.join('\t'.join(r) for r in rows[:200])
        category = classify_content(f'{source_name}\n{sheet.name}\n{searchable}')
        digest_input = json.dumps([source_name, sheet.name, len(rows), max_column, rows[:20]], ensure_ascii=False)
        digest = hashlib.sha256(digest_input.encode('utf-8')).hexdigest()[:20]
        entry = {
            'id': f'seed-sheet-{digest}' if builtin else uuid.uuid4().hex,
            'title': f'{os.path.splitext(source_name)[0]} · {sheet.name}',
            'category': category,
            'content_type': 'workbook_sheet',
            'file_type': 'EXCEL',
            'content': '',
            'tags': f'Excel 工作表 {sheet.name}' + ('（已截断超大表）' if truncated_rows else ''),
            'source': source_name,
            'sheet_name': sheet.name,
            'rows': rows,
            'column_widths': [14.0] * max_column,
            'header_row_index': header_idx,
            'header_rows': [header_idx],
            'cell_styles': {},
            'row_count': len(rows),
            'column_count': max_column,
            'truncated_rows': truncated_rows,
            'builtin': bool(builtin),
            'sensitive': bool(SENSITIVE_PATTERN.search(searchable)),
            'created_at': now,
            'updated_at': now,
        }
        if not builtin and path:
            entry['source_path'] = os.path.abspath(str(path))
        entries.append(entry)
    return entries


def extract_csv_entries(path, builtin=False, source=None):
    """Extract a CSV file as a structured workbook_sheet table entry."""
    text = read_text_file(path)
    if not text.strip():
        return []
    sample = text[:4096]
    delimiter = ','
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=',\t;|')
        delimiter = dialect.delimiter or ','
    except csv.Error:
        if '\t' in sample and ',' not in sample:
            delimiter = '\t'
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows = []
    max_column = 0
    truncated_rows = False
    for raw_row in reader:
        vals = [str(v).strip() for v in raw_row]
        while vals and not vals[-1]:
            vals.pop()
        if not vals:
            continue
        if len(rows) >= MAX_LARGE_WORKBOOK_ROWS:
            truncated_rows = True
            break
        max_column = max(max_column, len(vals))
        rows.append(vals)
    if not rows:
        return []
    for r in rows:
        if len(r) < max_column:
            r.extend([''] * (max_column - len(r)))
    source_name = source or os.path.basename(path)
    stem = os.path.splitext(source_name)[0]
    header_idx = detect_workbook_header_row(rows)
    now = datetime.datetime.now().isoformat(timespec='seconds')
    searchable = '\n'.join('\t'.join(r) for r in rows[:200])
    category = classify_content(f'{source_name}\n{searchable}')
    digest_input = json.dumps([source_name, len(rows), max_column, rows[:20]], ensure_ascii=False)
    digest = hashlib.sha256(digest_input.encode('utf-8')).hexdigest()[:20]
    entry = {
        'id': f'seed-csv-{digest}' if builtin else uuid.uuid4().hex,
        'title': stem,
        'category': category,
        'content_type': 'workbook_sheet',
        'file_type': 'CSV',
        'content': '',
        'tags': 'CSV 表格' + ('（已截断超大表）' if truncated_rows else ''),
        'source': source_name,
        'sheet_name': stem[:31] or 'CSV',
        'rows': rows,
        'column_widths': [14.0] * max_column,
        'header_row_index': header_idx,
        'header_rows': [header_idx],
        'cell_styles': {},
        'row_count': len(rows),
        'column_count': max_column,
        'truncated_rows': truncated_rows,
        'builtin': bool(builtin),
        'sensitive': bool(SENSITIVE_PATTERN.search(searchable)),
        'created_at': now,
        'updated_at': now,
    }
    if not builtin and path:
        entry['source_path'] = os.path.abspath(str(path))
    return [entry]


def extract_document_entries(path, password=None, builtin=False):
    extension = os.path.splitext(path)[1].lower()
    if extension in ('.xlsx', '.xlsm'):
        return extract_workbook_entries(path, password, builtin=builtin, source=os.path.basename(path))
    if extension == '.xls':
        return extract_xls_entries(path, builtin=builtin, source=os.path.basename(path))
    if extension == '.csv':
        return extract_csv_entries(path, builtin=builtin, source=os.path.basename(path))
    if extension in ('.docx', '.doc'):
        return [extract_word_entry(path, builtin=builtin, source=os.path.basename(path))]
    entries = organize_content(
        extract_document_text(path), source=os.path.basename(path), builtin=builtin,
        file_type=file_type_for_path(path),
    )
    if not builtin and path:
        abs_path = os.path.abspath(str(path))
        for entry in entries:
            entry['source_path'] = abs_path
    return entries


LARGE_WORKBOOK_BYTES = 2 * 1024 * 1024
MAX_LARGE_WORKBOOK_ROWS = 50_000


def _open_workbook(path, password=None, *, read_only=False):
    from openpyxl import load_workbook
    try:
        return load_workbook(path, read_only=read_only, data_only=True)
    except (zipfile.BadZipFile, OSError):
        if not password:
            raise PermissionError('PASSWORD_REQUIRED')
        import msoffcrypto
        decrypted = io.BytesIO()
        with open(path, 'rb') as stream:
            office = msoffcrypto.OfficeFile(stream)
            office.load_key(password=password)
            office.decrypt(decrypted)
        decrypted.seek(0)
        try:
            return load_workbook(decrypted, read_only=read_only, data_only=True)
        except (zipfile.BadZipFile, OSError, ValueError) as exc:
            raise ValueError('工作簿密码不正确或文件无法读取') from exc


def _cell_text(value):
    if value is None:
        return ''
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat(sep=' ') if isinstance(value, datetime.datetime) else value.isoformat()
    return str(value).strip()


def extract_workbook_entries(path, password=None, builtin=False, source=None):
    """Return one structured knowledge entry per non-empty worksheet."""
    from openpyxl.utils import get_column_letter

    try:
        file_size = os.path.getsize(path)
    except OSError:
        file_size = 0
    stream_mode = file_size > LARGE_WORKBOOK_BYTES
    workbook = _open_workbook(path, password, read_only=stream_mode)
    now = datetime.datetime.now().isoformat(timespec='seconds')
    source_name = source or os.path.basename(path)
    abs_path = '' if builtin or not path else os.path.abspath(str(path))
    entries = []
    try:
        for sheet in workbook.worksheets:
            if stream_mode:
                rows = []
                max_column = 0
                truncated_rows = False
                for raw_row in sheet.iter_rows(values_only=True):
                    texts = [_cell_text(v) for v in raw_row]
                    while texts and not texts[-1]:
                        texts.pop()
                    if not texts:
                        continue
                    if len(rows) >= MAX_LARGE_WORKBOOK_ROWS:
                        truncated_rows = True
                        break
                    max_column = max(max_column, len(texts))
                    rows.append(texts)
                if not rows:
                    continue
                for r in rows:
                    if len(r) < max_column:
                        r.extend([''] * (max_column - len(r)))
                max_row = len(rows)
                widths = [14.0] * max_column
                header_idx = detect_workbook_header_row(rows)
                header_rows = [header_idx]
                cell_styles = {}
                sample_rows = rows[:200]
                searchable = '\n'.join('\t'.join(r) for r in sample_rows)
                category = classify_content(f'{source_name}\n{sheet.title}\n{searchable}')
                digest_input = json.dumps([source_name, sheet.title, max_row, max_column, rows[:20], rows[-5:]], ensure_ascii=False)
                digest = hashlib.sha256(digest_input.encode('utf-8')).hexdigest()[:20]
                entry = {
                    'id': f'seed-sheet-{digest}' if builtin else uuid.uuid4().hex,
                    'title': f'{os.path.splitext(source_name)[0]} · {sheet.title}',
                    'category': category,
                    'content_type': 'workbook_sheet',
                    'file_type': 'EXCEL',
                    'content': '',
                    'tags': f'Excel 工作表 {sheet.title}' + ('（已截断超大表）' if truncated_rows else ''),
                    'source': source_name,
                    'sheet_name': sheet.title,
                    'rows': rows,
                    'column_widths': widths,
                    'header_row_index': header_idx,
                    'header_rows': header_rows,
                    'cell_styles': cell_styles,
                    'row_count': max_row,
                    'column_count': max_column,
                    'truncated_rows': truncated_rows,
                    'builtin': bool(builtin),
                    'sensitive': bool(SENSITIVE_PATTERN.search(searchable)),
                    'created_at': now,
                    'updated_at': now,
                }
                if abs_path:
                    entry['source_path'] = abs_path
                entries.append(entry)
                continue

            # Determine real rectangle from non-empty cells instead of max_row.
            nonempty = [
                (row, column, cell)
                for (row, column), cell in sheet._cells.items()
                if _cell_text(cell.value)
            ]
            if not nonempty:
                continue
            max_row = max(item[0] for item in nonempty)
            max_column = max(item[1] for item in nonempty)
            rows = [
                [_cell_text(sheet.cell(row=row, column=column).value) for column in range(1, max_column + 1)]
                for row in range(1, max_row + 1)
            ]

            # Record horizontal merge spans in top rows to avoid misidentifying banner titles as column headers
            merged_row_spans: dict[int, int] = {}
            try:
                for mrange in getattr(sheet.merged_cells, 'ranges', ()) or ():
                    min_r = int(mrange.min_row) - 1
                    span = int(mrange.max_col) - int(mrange.min_col) + 1
                    if 0 <= min_r < 10 and span > 1:
                        merged_row_spans[min_r] = max(merged_row_spans.get(min_r, 1), span)
            except Exception:
                pass

            widths = []
            for column in range(1, max_column + 1):
                width = sheet.column_dimensions[get_column_letter(column)].width
                widths.append(round(min(max(float(width or 10), 5), 60), 1))

            header_rows = []
            cell_styles = {}
            for row, column, cell in nonempty:
                fill_rgb = getattr(getattr(cell.fill, 'fgColor', None), 'rgb', None)
                fill_rgb = fill_rgb[-6:] if isinstance(fill_rgb, str) and len(fill_rgb) >= 6 else ''
                bold = bool(cell.font and cell.font.bold)
                if row <= 30 and (bold or (fill_rgb and fill_rgb not in ('000000', 'FFFFFF'))):
                    header_rows.append(row - 1)
                if bold or (fill_rgb and fill_rgb not in ('000000', 'FFFFFF')):
                    style = {}
                    if bold:
                        style['bold'] = True
                    if fill_rgb and fill_rgb not in ('000000', 'FFFFFF'):
                        style['background'] = f'#{fill_rgb}'
                    cell_styles[f'{row - 1},{column - 1}'] = style
            header_idx = detect_workbook_header_row(rows, merged_row_spans)
            if not header_rows:
                header_rows = [header_idx]
            elif header_idx not in header_rows:
                header_rows.append(header_idx)

            searchable = '\n'.join('\t'.join(row) for row in rows)
            category = classify_content(f'{source_name}\n{sheet.title}\n{searchable}')
            digest_input = json.dumps([source_name, sheet.title, rows], ensure_ascii=False, separators=(',', ':'))
            digest = hashlib.sha256(digest_input.encode('utf-8')).hexdigest()[:20]
            entry = {
                'id': f'seed-sheet-{digest}' if builtin else uuid.uuid4().hex,
                'title': f'{os.path.splitext(source_name)[0]} · {sheet.title}',
                'category': category,
                'content_type': 'workbook_sheet',
                'file_type': 'EXCEL',
                'content': '',
                'tags': f'Excel 工作表 {sheet.title}',
                'source': source_name,
                'sheet_name': sheet.title,
                'rows': rows,
                'column_widths': widths,
                'header_row_index': header_idx,
                'header_rows': sorted(set(header_rows)),
                'cell_styles': cell_styles,
                'row_count': max_row,
                'column_count': max_column,
                'builtin': bool(builtin),
                'sensitive': bool(SENSITIVE_PATTERN.search(searchable)),
                'created_at': now,
                'updated_at': now,
            }
            if abs_path:
                entry['source_path'] = abs_path
            entries.append(entry)
    finally:
        workbook.close()
    return entries


def extract_workbook_text(path, password=None):
    """Compatibility helper for callers that explicitly need plain text."""
    entries = extract_workbook_entries(path, password)
    blocks = []
    for entry in entries:
        blocks.append(
            f"Excel: {entry['source']}\nSheet: {entry['sheet_name']}\n"
            + '\n'.join('\t'.join(row) for row in entry['rows'])
        )
    return '\n\n================================================================\n\n'.join(blocks)


def split_content(text):
    normalized = str(text or '').replace('\r\n', '\n').replace('\r', '\n').strip()
    if not normalized:
        return []
    sections = re.split(r'(?m)^\s*(?:={12,}|-{20,}|\*{20,})\s*$', normalized)
    result = []
    for section in sections:
        section = section.strip()
        if not section:
            continue
        if len(section) <= 6500:
            result.append(section)
            continue
        paragraphs = [item.strip() for item in re.split(r'\n{3,}', section) if item.strip()]
        current = []
        current_size = 0
        for paragraph in paragraphs or [section]:
            if current and current_size + len(paragraph) > 5000:
                result.append('\n\n'.join(current))
                current, current_size = [], 0
            current.append(paragraph)
            current_size += len(paragraph)
        if current:
            result.append('\n\n'.join(current))
    return result


def classify_content(content):
    lowered = content.casefold()
    scores = {
        category: sum(lowered.count(keyword.casefold()) for keyword in keywords)
        for category, keywords in CATEGORY_KEYWORDS.items()
    }
    if not any(scores.values()):
        return 'other'
    if scores['database'] and ('jdbc:' in lowered or 'service_name' in lowered or 'oracle' in lowered):
        scores['database'] += 3
    return max(scores, key=scores.get)


def suggest_title(content, category, sequence=1):
    lines = [re.sub(r'^\s*[#>*\-]+\s*', '', line).strip() for line in content.splitlines()]
    candidates = [line for line in lines if line]
    for line in candidates[:8]:
        if len(line) <= 58 and not re.search(r'(?i)password|密码|jdbc:|https?://|\bselect\b', line):
            return line
    label = CATEGORIES.get(category, CATEGORIES['other'])
    if candidates:
        snippet = re.sub(r'\s+', ' ', candidates[0])[:32]
        return f'{label} · {snippet}'
    return f'{label} {sequence:03d}'


def organize_content(text, source='直接粘贴', builtin=False, file_type=None):
    now = datetime.datetime.now().isoformat(timespec='seconds')
    entries = []
    for index, content in enumerate(split_content(text), 1):
        category = classify_content(content)
        digest = hashlib.sha256(content.encode('utf-8')).hexdigest()[:20]
        entries.append({
            'id': f'seed-{digest}' if builtin else uuid.uuid4().hex,
            'title': suggest_title(content, category, index),
            'category': category,
            'content_type': 'text_document',
            'file_type': file_type or file_type_for_path(source),
            'content': content,
            'tags': '',
            'source': source,
            'builtin': bool(builtin),
            'sensitive': bool(SENSITIVE_PATTERN.search(content)),
            'created_at': now,
            'updated_at': now,
        })
    return entries


def load_seed_entries():
    """加载内置说明种子（安全空模板；禁止把真实环境账密打进 resources）。"""
    entries = []
    for filename, source in (('private_knowledge_seed.txt', '内置说明（安全模板）'),):
        path = _resource_path(filename)
        if os.path.exists(path):
            try:
                text = read_text_file(path)
            except (OSError, ValueError, TypeError):
                continue
            body = '\n'.join(
                line for line in text.splitlines()
                if line.strip() and not line.strip().startswith('#')
            ).strip()
            if body:
                entries.extend(organize_content(body, source=source, builtin=True))
    workbook_seed = _resource_path('private_knowledge_seed_workbooks.json')
    try:
        with open(workbook_seed, 'r', encoding='utf-8') as stream:
            loaded = json.load(stream)
        if isinstance(loaded, list):
            for entry in loaded:
                if not isinstance(entry, dict):
                    continue
                blob = ' '.join(
                    str(entry.get(k, '')) for k in ('title', 'source', 'tags', 'content')
                )
                rows = entry.get('rows') or []
                if rows:
                    blob += ' ' + ' '.join(
                        str(cell) for row in rows[:30] for cell in (row or [])[:12]
                    )
                if SENSITIVE_PATTERN.search(blob) and entry.get('builtin', True):
                    continue
                entries.append(dict(entry, builtin=True))
    except (OSError, ValueError, TypeError):
        pass
    return entries


def load_custom_entries(path=None):
    target = path or PRIVATE_KNOWLEDGE_FILE
    try:
        with open(target, 'r', encoding='utf-8') as stream:
            loaded = json.load(stream)
        if not isinstance(loaded, list):
            return []
        return [
            entry for entry in loaded
            if isinstance(entry, dict) and (entry.get('content') or entry.get('rows'))
        ]
    except (OSError, ValueError, TypeError):
        return []


def merge_knowledge_entries(seed_entries, custom_entries):
    """合并内置种子与本机条目：自定义覆盖同 id 种子，再套置顶状态。"""
    from tools.list_pin import apply_namespace_pins
    custom = [entry for entry in (custom_entries or []) if isinstance(entry, dict)]
    seeds = [entry for entry in (seed_entries or []) if isinstance(entry, dict)]
    overrides = {
        entry.get('base_seed_id'): entry
        for entry in custom
        if entry.get('base_seed_id')
    }
    entries = [overrides.get(entry.get('id'), entry) for entry in seeds]
    entries.extend(entry for entry in custom if not entry.get('base_seed_id'))
    return apply_namespace_pins(entries, 'knowledge')


def collect_knowledge_entries():
    """从磁盘加载完整学习库，供主界面与悬浮窗共用。"""
    return merge_knowledge_entries(load_seed_entries(), load_custom_entries())


def save_custom_entries(entries, path=None):
    target = path or PRIVATE_KNOWLEDGE_FILE
    if path is None:
        ensure_config_dir()
    else:
        os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
    custom = [dict(entry, builtin=False) for entry in entries if not entry.get('builtin')]
    with open(target, 'w', encoding='utf-8') as stream:
        json.dump(custom, stream, ensure_ascii=False, indent=2)


def entry_fingerprint(entry):
    if entry.get('content_type') == 'workbook_sheet':
        value = [entry.get('source', ''), entry.get('sheet_name', ''), entry.get('rows', [])]
        return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8')).hexdigest()
    return hashlib.sha256(str(entry.get('content', '')).strip().encode('utf-8')).hexdigest()


def export_workbook_entry(entry, path, row_indexes=None, column_indexes=None):
    """Export all or a visible subset of one structured worksheet."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    rows = entry.get('rows', [])
    row_indexes = list(range(len(rows))) if row_indexes is None else list(row_indexes)
    column_count = entry.get('column_count') or max((len(row) for row in rows), default=0)
    column_indexes = list(range(column_count)) if column_indexes is None else list(column_indexes)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = str(entry.get('sheet_name') or 'Sheet1')[:31]
    styles = entry.get('cell_styles', {})
    for output_row, source_row in enumerate(row_indexes, 1):
        source_values = rows[source_row] if source_row < len(rows) else []
        for output_column, source_column in enumerate(column_indexes, 1):
            value = source_values[source_column] if source_column < len(source_values) else ''
            cell = sheet.cell(output_row, output_column, value=value or None)
            style = styles.get(f'{source_row},{source_column}', {})
            if style.get('bold'):
                cell.font = Font(bold=True)
            background = str(style.get('background', '')).lstrip('#')
            if len(background) == 6:
                cell.fill = PatternFill('solid', fgColor=background)
    widths = entry.get('column_widths', [])
    for output_column, source_column in enumerate(column_indexes, 1):
        if source_column < len(widths):
            sheet.column_dimensions[get_column_letter(output_column)].width = widths[source_column]
    header_idx = workbook_header_row_index(entry)
    if header_idx is not None and header_idx in row_indexes:
        out_header_pos = row_indexes.index(header_idx)
        sheet.freeze_panes = f'A{out_header_pos + 2}'
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    workbook.save(path)
    workbook.close()
    return path


def export_word_entry(entry, path):
    document = Document()
    blocks = []
    document_html = str(entry.get('document_html', ''))
    if document_html:
        class WordHtmlParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.blocks = []
                self.paragraph = None
                self.heading_level = 0
                self.table = None
                self.row = None
                self.cell = None
                self.skip = 0

            def handle_starttag(self, tag, _attrs):
                tag = tag.lower()
                if tag in ('style', 'script', 'head'):
                    self.skip += 1
                elif tag == 'table':
                    self.table = []
                elif tag == 'tr' and self.table is not None:
                    self.row = []
                elif tag in ('td', 'th') and self.row is not None:
                    self.cell = []
                elif tag in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6') and self.cell is None:
                    self.heading_level = int(tag[1])
                    self.paragraph = []
                elif tag in ('p', 'li') and self.cell is None:
                    self.heading_level = 0
                    self.paragraph = []
                elif tag == 'br':
                    target = self.cell if self.cell is not None else self.paragraph
                    if target is not None:
                        target.append('\n')

            def handle_endtag(self, tag):
                tag = tag.lower()
                if tag in ('style', 'script', 'head') and self.skip:
                    self.skip -= 1
                elif tag in ('td', 'th') and self.cell is not None:
                    self.row.append(''.join(self.cell).strip())
                    self.cell = None
                elif tag == 'tr' and self.row is not None:
                    if self.row:
                        self.table.append(self.row)
                    self.row = None
                elif tag == 'table' and self.table is not None:
                    self.blocks.append(('table', self.table))
                    self.table = None
                elif tag in ('h1', 'h2', 'h3', 'h4', 'h5', 'h6') and self.paragraph is not None:
                    self.blocks.append((f'h{self.heading_level or 1}', ''.join(self.paragraph).strip()))
                    self.paragraph = None
                    self.heading_level = 0
                elif tag in ('p', 'li') and self.paragraph is not None:
                    self.blocks.append(('paragraph', ''.join(self.paragraph).strip()))
                    self.paragraph = None

            def handle_data(self, data):
                if self.skip:
                    return
                target = self.cell if self.cell is not None else self.paragraph
                if target is not None:
                    target.append(data)

        parser = WordHtmlParser()
        parser.feed(document_html)
        blocks = parser.blocks
    if blocks:
        for kind, value in blocks:
            if kind.startswith('h') and kind[1:].isdigit():
                if value:
                    document.add_heading(value, level=min(4, max(1, int(kind[1:]))))
            elif kind == 'paragraph':
                document.add_paragraph(value)
            elif value:
                column_count = max((len(row) for row in value), default=1)
                table = document.add_table(rows=len(value), cols=column_count)
                table.style = 'Table Grid'
                for row_index, row in enumerate(value):
                    for column_index, cell_value in enumerate(row):
                        if column_index < column_count:
                            table.cell(row_index, column_index).text = cell_value
    else:
        for line in str(entry.get('content', '')).splitlines() or ['']:
            document.add_paragraph(line)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    document.save(path)
    return path


# ── 搜索引擎：预建内存索引 + 精准音节全拼 + 跨字段多词 AND + 相关度打分 ──

_SEARCH_INDEX: dict[str, dict] = {}
_INDEX_BUILT = False


def _entry_index_signature(entry: dict) -> tuple:
    is_wb = entry.get('content_type') == 'workbook_sheet'
    rows = entry.get('rows') if is_wb else None
    sample_tail = ''
    if rows:
        first_r = '|'.join(str(c) for c in (rows[0] or [])[:8])
        last_r = '|'.join(str(c) for c in (rows[-1] or [])[:8])
        sample_tail = f'{len(rows)}:{first_r}:{last_r}'
    else:
        content = str(entry.get('content') or '')
        sample_tail = f'{len(content)}:{content[:40]}:{content[-40:]}'
    return (
        str(entry.get('updated_at') or ''),
        str(entry.get('title') or ''),
        str(entry.get('tags') or ''),
        str(entry.get('source') or ''),
        str(entry.get('sheet_name') or ''),
        sample_tail,
    )


def _build_entry_index_record(entry: dict) -> dict:
    from tools.pinyin_search import build_search_blob, normalize_query
    title = str(entry.get('title') or '')
    tags = str(entry.get('tags') or '')
    source = str(entry.get('source') or '')
    sheet_name = str(entry.get('sheet_name') or '')

    meta_fields = []
    for key, val in (('title', title), ('sheet_name', sheet_name), ('tags', tags), ('source', source)):
        s = val.strip()
        if s:
            meta_fields.append((key, s.casefold(), normalize_query(s), build_search_blob(s)))

    rec: dict = {
        'sig': _entry_index_signature(entry),
        'is_wb': entry.get('content_type') == 'workbook_sheet',
        'title_raw': title.casefold(),
        'title_norm': normalize_query(title),
        'meta_fields': meta_fields,
    }
    if rec['is_wb']:
        rows = plaintext_workbook_rows(entry)
        row_raws = []
        row_norms = []
        for row in rows:
            joined = ' '.join(cell.strip() for cell in row if cell.strip())
            row_raws.append(joined.casefold())
            row_norms.append(normalize_query(joined))
        rec['rows'] = rows
        rec['row_raws'] = row_raws
        rec['row_norms'] = row_norms
        rec['row_blobs'] = {}
    else:
        content = str(entry.get('content') or '')
        rec['content_orig'] = content
        rec['content_raw'] = content.casefold()
        rec['content_norm'] = normalize_query(content)
        rec['content_blob'] = build_search_blob(content)
    return rec


def _get_entry_index(entry: dict) -> dict:
    eid = entry.get('id')
    sig = _entry_index_signature(entry)
    if eid:
        cached = _SEARCH_INDEX.get(eid)
        if isinstance(cached, dict) and cached.get('sig') == sig:
            return cached
        built = _build_entry_index_record(entry)
        _SEARCH_INDEX[eid] = built
        return built
    return _build_entry_index_record(entry)


def rebuild_search_index(entries: list) -> None:
    """全量重建索引（导入/启动时调用）。"""
    global _INDEX_BUILT
    _SEARCH_INDEX.clear()
    for entry in entries or []:
        eid = entry.get('id')
        if eid:
            _SEARCH_INDEX[eid] = _build_entry_index_record(entry)
    _INDEX_BUILT = True


def update_entry_index(entry: dict) -> None:
    """单条目增量更新（新增/编辑时调用）。"""
    eid = entry.get('id')
    if eid:
        _SEARCH_INDEX[eid] = _build_entry_index_record(entry)


def remove_entry_index(entry_id: str) -> None:
    """删除条目时清除索引。"""
    _SEARCH_INDEX.pop(entry_id, None)


def _term_needs_pinyin(term: str) -> bool:
    """纯拉丁词且长度 >= 3 时才允许在长正文/表格行里做音节边界全拼回退。"""
    if len(term) < 3:
        return False
    return all('a' <= ch <= 'z' for ch in term)


def _row_matches_terms(rec: dict, row_index: int, terms: list[str]) -> tuple[bool, bool]:
    """Return (matched, is_exact_all) for one plaintext row against normalized terms."""
    from tools.pinyin_search import build_search_blob, match_query
    raw_text = rec['row_raws'][row_index]
    if not raw_text:
        return False, False
    norm_text = rec['row_norms'][row_index]
    all_exact = True
    for term in terms:
        if term in raw_text or term in norm_text:
            continue
        all_exact = False
        if not _term_needs_pinyin(term):
            return False, False
        blobs = rec['row_blobs']
        blob = blobs.get(row_index)
        if blob is None:
            cells = [c.strip() for c in rec['rows'][row_index] if c.strip()]
            blob = build_search_blob(*cells)
            blobs[row_index] = blob
        if not match_query(blob, term, allow_initials=False):
            return False, False
    return True, all_exact


def _row_text(row) -> str:
    return ' '.join(str(value).strip() for value in (row or []) if str(value).strip())


def row_matches_query(row, query: str) -> bool:
    """单行明文匹配：精确原文 + 音节边界全拼（不在大表里启用 2 字母首字母乱撞）。"""
    from tools.pinyin_search import build_search_blob, match_query, normalize_query
    cells = [str(value).strip() for value in (row or []) if str(value).strip()]
    if not cells:
        return False
    raw_q = str(query or '').strip()
    if not raw_q:
        return True
    terms = [term for term in normalize_query(raw_q).split() if term]
    if not terms:
        return False
    joined_raw = ' '.join(cells).casefold()
    joined_norm = normalize_query(joined_raw)
    if all(term in joined_raw or term in joined_norm for term in terms):
        return True
    blob = None
    for term in terms:
        if term in joined_raw or term in joined_norm:
            continue
        if not _term_needs_pinyin(term):
            return False
        if blob is None:
            blob = build_search_blob(*cells)
        if not match_query(blob, term, allow_initials=False):
            return False
    return True


def _meta_term_match_level(rec: dict, term: str) -> tuple[str, int]:
    """Return (field_key, score_delta) for one term against entry metadata (supports initials)."""
    from tools.pinyin_search import match_query
    best_key = ''
    best_score = 0
    for key, raw_low, norm_val, blob in rec['meta_fields']:
        if term in raw_low or term in norm_val:
            sc = 220 if key == 'title' else 130
        elif match_query(blob, term, allow_initials=True):
            sc = 105 if key == 'title' else 60
        else:
            sc = 0
        if sc > best_score:
            best_score = sc
            best_key = key
    return best_key, best_score


def _format_row_snippet(row: list[str], header_row: list[str], terms: list[str], sensitive_columns, max_len: int = 86) -> str:
    """Build a readable compact snippet highlighting the matched cells in a spreadsheet row."""
    matched_parts: list[str] = []
    fallback_parts: list[str] = []
    for idx, cell in enumerate(row):
        val = str(cell or '').strip()
        if not val:
            continue
        low = val.casefold()
        val = workbook_display_value(val, idx, sensitive_columns)
        col_name = str(header_row[idx]).strip() if idx < len(header_row) else ''
        col_name = workbook_display_value(col_name, idx, sensitive_columns, header=True)
        piece = f'{col_name}: {val}' if col_name and col_name != val else val
        if any(t in low for t in terms):
            matched_parts.append(piece)
        elif len(fallback_parts) < 3:
            fallback_parts.append(piece)
    chosen = matched_parts or fallback_parts
    text = ' · '.join(chosen[:3])
    if len(text) > max_len:
        text = text[: max_len - 1] + '…'
    return text


def score_entry_match(entry: dict, query: str) -> dict | None:
    """Evaluate query against one entry with cross-field AND + relevance scoring."""
    from tools.pinyin_search import find_term_spans, match_query, match_snippet, normalize_query

    raw_q = str(query or '').strip()
    if not raw_q:
        return {
            'entry': entry,
            'score': 0,
            'hit_count': 0,
            'matched_rows': [],
            'row_filter_terms': [],
            'snippet': '',
            'match_kind': '',
        }
    norm_q = normalize_query(raw_q)
    terms = [t for t in norm_q.split() if t]
    if not terms:
        return None

    rec = _get_entry_index(entry)
    raw_low = raw_q.casefold()
    score = 0

    # Title exact / prefix boosts
    if raw_low == rec['title_raw'] or norm_q == rec['title_norm']:
        score += 1000
    elif rec['title_raw'].startswith(raw_low) or rec['title_norm'].startswith(norm_q):
        score += 550
    elif raw_low in rec['title_raw'] or norm_q in rec['title_norm']:
        score += 360

    matched_meta_terms: list[str] = []
    unmatched_terms: list[str] = []
    for term in terms:
        fkey, fscore = _meta_term_match_level(rec, term)
        if fscore > 0:
            matched_meta_terms.append(term)
            score += fscore
        else:
            unmatched_terms.append(term)

    if rec['is_wb']:
        rows = rec['rows']
        header_idx = workbook_header_row_index(entry)
        header_row = rows[header_idx] if (header_idx is not None and header_idx < len(rows)) else []

        if not unmatched_terms:
            # All terms hit metadata; also check rows for extra relevance boost & row highlights
            matched_rows = []
            exact_row_hits = 0
            for r_idx in range(len(rows)):
                if r_idx == header_idx:
                    continue
                ok, is_exact = _row_matches_terms(rec, r_idx, terms)
                if ok:
                    matched_rows.append(r_idx)
                    if is_exact:
                        exact_row_hits += 1
            if matched_rows:
                score += 120 + min(140, len(matched_rows) * 12) + (60 if exact_row_hits else 0)
                snippet = _format_row_snippet(rows[matched_rows[0]], header_row, terms, workbook_sensitive_columns(entry))
            else:
                snippet = f"工作表：{entry.get('sheet_name') or ''}（{max(0, len(rows) - (1 if header_idx is not None else 0))} 行）"
            return {
                'entry': entry,
                'score': score,
                'hit_count': len(matched_rows),
                'matched_rows': matched_rows,
                'row_filter_terms': terms if matched_rows else [],
                'snippet': snippet,
                'match_kind': 'meta+rows' if matched_rows else 'meta',
            }

        # Cross-field or pure-row search: every row must match unmatched_terms
        matched_rows = []
        exact_row_hits = 0
        all_terms_single_row = False
        for r_idx in range(len(rows)):
            if r_idx == header_idx:
                continue
            ok, is_exact = _row_matches_terms(rec, r_idx, unmatched_terms)
            if ok:
                matched_rows.append(r_idx)
                if is_exact:
                    exact_row_hits += 1
                if not all_terms_single_row and matched_meta_terms:
                    ok_all, _ = _row_matches_terms(rec, r_idx, terms)
                    if ok_all:
                        all_terms_single_row = True

        if not matched_rows:
            return None

        score += (160 if exact_row_hits else 50) + min(150, len(matched_rows) * 12)
        if all_terms_single_row:
            score += 90
        snippet = _format_row_snippet(rows[matched_rows[0]], header_row, unmatched_terms, workbook_sensitive_columns(entry))
        return {
            'entry': entry,
            'score': score,
            'hit_count': len(matched_rows),
            'matched_rows': matched_rows,
            'row_filter_terms': unmatched_terms,
            'snippet': snippet,
            'match_kind': 'cross' if matched_meta_terms else 'rows',
        }

    # Text / Word document
    content_raw = rec['content_raw']
    content_norm = rec['content_norm']
    content_blob = rec['content_blob']
    exact_body_terms = 0
    pinyin_body_terms = 0
    for term in unmatched_terms:
        if term in content_raw or term in content_norm:
            exact_body_terms += 1
        elif _term_needs_pinyin(term) and match_query(content_blob, term, allow_initials=False):
            pinyin_body_terms += 1
        else:
            return None

    # Count exact spans in body for relevance + snippet
    span_query = ' '.join(unmatched_terms or terms)
    spans = find_term_spans(rec['content_orig'], span_query)
    if spans:
        score += 150 + min(140, len(spans) * 10)
    elif exact_body_terms:
        score += 120
    elif pinyin_body_terms:
        score += 45

    snippet = match_snippet(rec['content_orig'], span_query, radius=24, max_len=86) if rec['content_orig'] else ''
    return {
        'entry': entry,
        'score': score,
        'hit_count': len(spans),
        'matched_rows': [],
        'row_filter_terms': [],
        'snippet': snippet,
        'match_kind': 'body' if unmatched_terms else 'meta',
    }


def entry_matches_query(entry: dict, query: str) -> bool:
    """判断单条学习资料是否命中（明文全表 + 跨字段多词 AND + 精准音节全拼）。"""
    return score_entry_match(entry, query) is not None


def workbook_context_header_rows(entry: dict) -> set[int]:
    """返回工作表当前生效的表头行集合（兼容历史 header_rows 与新版 header_row_index）。"""
    h = workbook_header_row_index(entry)
    return {h} if h is not None else set()


def workbook_visible_row_indexes(entry: dict, query: str, *, display_rows=None) -> list[int] | None:
    """None 表示整表显示；否则返回全表命中的源行号列表（含表头行）。"""
    raw_q = str(query or '').strip()
    if not raw_q:
        return None
    if display_rows is not None:
        probe = dict(entry, id='', rows=display_rows)
        info = score_entry_match(probe, raw_q)
    else:
        info = score_entry_match(entry, raw_q)
    if info is None:
        h = workbook_header_row_index(entry)
        return [h] if h is not None else []
    # 当所有查询词都已命中工作簿/工作表元信息（例如直接搜 Sheet 名）时，展示整张工作表而非把表裁碎
    if info['match_kind'] in ('meta', 'meta+rows'):
        return None
    h = workbook_header_row_index(entry)
    visible = list(info['matched_rows'])
    if h is not None and h not in visible:
        visible.insert(0, h)
    return visible


def search_entries_detailed(entries, query='', category='all') -> list[dict]:
    """返回带相关度得分、命中行数与上下文摘要的检索结果列表。"""
    from tools.list_pin import is_pinned, sort_with_pin

    raw_q = str(query or '').strip()
    matched: list[dict] = []
    for entry in entries or []:
        if category != 'all' and entry.get('category') != category:
            continue
        info = score_entry_match(entry, raw_q)
        if info is not None:
            matched.append(info)

    if not raw_q:
        ordered = sort_with_pin(
            [item['entry'] for item in matched],
            secondary_key=lambda e: (
                str(e.get('updated_at') or e.get('created_at') or ''),
                str(e.get('title') or ''),
            ),
        )
        by_id = {item['entry'].get('id'): item for item in matched}
        return [by_id[e.get('id')] for e in ordered if e.get('id') in by_id]

    matched.sort(
        key=lambda item: (
            int(item['score']) + (15 if is_pinned(item['entry']) else 0),
            int(item['hit_count']),
            str(item['entry'].get('updated_at') or item['entry'].get('created_at') or ''),
            str(item['entry'].get('title') or ''),
        ),
        reverse=True,
    )
    return matched


def search_entries(entries, query='', category='all'):
    """支持中文原文 / 音节边界全拼 / 元数据首字母 / 跨字段多词 AND 与相关度排序。"""
    return [item['entry'] for item in search_entries_detailed(entries, query=query, category=category)]


def group_knowledge_results(detailed_results: list[dict], all_entries: list[dict], query: str = '') -> list[dict]:
    """将同工作簿的多个 Sheet 动态聚合为左侧 1 条记录，保留最佳命中 Sheet 与命中计数。"""
    from tools.list_pin import is_pinned

    sheets_by_group: dict[tuple, list[dict]] = {}
    for entry in all_entries or []:
        if entry.get('content_type') == 'workbook_sheet':
            gkey = workbook_group(entry)
            sheets_by_group.setdefault(gkey, []).append(entry)

    grouped: list[dict] = []
    wb_buckets: dict[tuple, dict] = {}
    for item in detailed_results:
        entry = item['entry']
        if entry.get('content_type') != 'workbook_sheet':
            grouped.append({
                'kind': 'single',
                'group_key': (entry.get('id'),),
                'primary': entry,
                'sheets': [],
                'matched_sheets': {},
                'total_hits': int(item.get('hit_count') or 0),
                'matched_sheet_count': 0,
                'score': int(item.get('score') or 0),
                'snippet': str(item.get('snippet') or ''),
                'pinned': is_pinned(entry),
            })
            continue
        gkey = workbook_group(entry)
        bucket = wb_buckets.get(gkey)
        all_sheets = sheets_by_group.get(gkey) or [entry]
        has_query = bool(str(query or '').strip())
        if bucket is None:
            bucket = {
                'kind': 'workbook_group',
                'group_key': gkey,
                'primary': entry if has_query else all_sheets[0],
                'sheets': list(all_sheets),
                'matched_sheets': {},
                'total_hits': 0,
                'matched_sheet_count': 0,
                'score': int(item.get('score') or 0),
                'snippet': str(item.get('snippet') or ''),
                'pinned': any(is_pinned(s) for s in all_sheets),
            }
            wb_buckets[gkey] = bucket
            grouped.append(bucket)
        sid = entry.get('id')
        hits = int(item.get('hit_count') or 0)
        if sid:
            bucket['matched_sheets'][sid] = hits
        if has_query:
            bucket['matched_sheet_count'] += 1
            bucket['total_hits'] += hits
        if has_query and int(item.get('score') or 0) > bucket['score']:
            bucket['score'] = int(item.get('score') or 0)
            bucket['primary'] = entry
            if item.get('snippet'):
                bucket['snippet'] = str(item.get('snippet') or '')
        elif not bucket['snippet'] and item.get('snippet'):
            bucket['snippet'] = str(item.get('snippet') or '')

    return grouped
