# -*- coding: utf-8 -*-
"""一键提签：按环境 SVN 克隆最新签文档，填需求后 import。"""

from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import tempfile

from config import TICKET_SUBMIT_FILE, ensure_config_dir
from tools.requirements import requirement_codes_display, requirement_systems


TICKET_ENVS = ('SIT', 'INT', 'UAT')
TICKET_FOLDER_RE = re.compile(
    r'^(?P<env>[A-Z]+)_(?P=env)_(?P<code>[A-Za-z0-9]+)_(?P<date>\d{8})(?P<slot>\d{1,2})(?P<seq>[A-Z])-(?P<owner>.+)$'
)
HEADER_ALIASES = {
    '系统名': ('系统名',),
    '序号': ('序号',),
    '标签名称': ('标签名称',),
    '上线时间': ('上线时间',),
    '需求编号': ('需求编号',),
    '功能描述': ('功能描述',),
    '文件个数': ('文件个数',),
    '程序清单': ('修改的程序清单与修改说明', '程序清单', '修改的程序清单'),
    '责任人': ('责任人',),
    '升级环境地址': ('升级环境地址', '升级环境'),
    '是否有jar包': ('是否有jar包',),
    '是否有SQL': ('是否有SQL',),
    '备注': ('备注',),
}


def default_ticket_profiles():
    return [
        {
            'id': 'ecif',
            'name': '客户信息平台',
            'folder_code': 'ECIF',
            'source_systems': ['客户信息平台（ECIF）'],
            'owner_default': '李浩鹏',
            'seed_xls': '',
            'envs': {
                'SIT': {'svn_url': '', 'host': ''},
                'INT': {'svn_url': '', 'host': ''},
                'UAT': {'svn_url': '', 'host': ''},
            },
        },
        {
            'id': 'prpcar-share',
            'name': '车险共享中心',
            'folder_code': 'prpcar',
            'source_systems': ['车险承保中心', '共享中心'],
            'owner_default': '李浩鹏',
            'seed_xls': '',
            'envs': {
                'SIT': {'svn_url': '', 'host': ''},
                'INT': {'svn_url': '', 'host': ''},
                'UAT': {'svn_url': '', 'host': ''},
            },
        },
    ]


def _clean_text(value):
    return str(value or '').strip()


def _normalize_env_block(raw):
    item = raw if isinstance(raw, dict) else {}
    return {
        'svn_url': _clean_text(item.get('svn_url')),
        'host': _clean_text(item.get('host')),
    }


def normalize_ticket_profile(raw):
    item = dict(raw or {})
    item['id'] = _clean_text(item.get('id')) or os.urandom(4).hex()
    item['name'] = _clean_text(item.get('name')) or '未命名提签族'
    item['folder_code'] = _clean_text(item.get('folder_code')) or 'SYS'
    systems = []
    for value in item.get('source_systems') or []:
        name = _clean_text(value)
        if name and name not in systems:
            systems.append(name)
    item['source_systems'] = systems
    item['owner_default'] = _clean_text(item.get('owner_default')) or '李浩鹏'
    item['seed_xls'] = _clean_text(item.get('seed_xls'))
    envs = item.get('envs') if isinstance(item.get('envs'), dict) else {}
    item['envs'] = {env: _normalize_env_block(envs.get(env)) for env in TICKET_ENVS}
    return item


def _read_ticket_store(path=None):
    target = path or TICKET_SUBMIT_FILE
    try:
        with open(target, 'r', encoding='utf-8') as stream:
            loaded = json.load(stream)
        if isinstance(loaded, dict):
            return loaded
        if isinstance(loaded, list):
            return {'profiles': loaded}
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _write_ticket_store(payload, path=None):
    target = path or TICKET_SUBMIT_FILE
    if path is None:
        ensure_config_dir()
    else:
        os.makedirs(os.path.dirname(os.path.abspath(target)) or '.', exist_ok=True)
    with open(target, 'w', encoding='utf-8') as stream:
        json.dump(payload, stream, ensure_ascii=False, indent=2)
    return target


def load_ticket_profiles(path=None):
    loaded = _read_ticket_store(path)
    raw = loaded.get('profiles')
    if isinstance(raw, list) and raw:
        return [normalize_ticket_profile(item) for item in raw if isinstance(item, dict)]
    return [normalize_ticket_profile(item) for item in default_ticket_profiles()]


def save_ticket_profiles(profiles, path=None):
    payload = dict(_read_ticket_store(path))
    payload['profiles'] = [
        normalize_ticket_profile(item) for item in (profiles or []) if isinstance(item, dict)
    ]
    return _write_ticket_store(payload, path)


def load_last_submit(path=None):
    last = _read_ticket_store(path).get('last_submit')
    return dict(last) if isinstance(last, dict) else {}


def save_last_submit(last, path=None):
    payload = dict(_read_ticket_store(path))
    if not payload.get('profiles'):
        payload['profiles'] = [normalize_ticket_profile(item) for item in default_ticket_profiles()]
    payload['last_submit'] = dict(last or {})
    return _write_ticket_store(payload, path)


def configured_ticket_profiles(profiles=None):
    result = []
    for item in (profiles if profiles is not None else load_ticket_profiles()):
        profile = normalize_ticket_profile(item)
        if any(profile['envs'][env]['svn_url'] for env in TICKET_ENVS):
            result.append(profile)
    return result


def default_slot(now=None):
    """上午默认 10，下午默认 15。"""
    moment = now or datetime.datetime.now()
    return '10' if moment.hour < 12 else '15'


def parse_ticket_folder(name):
    text = _clean_text(name).rstrip('/')
    match = TICKET_FOLDER_RE.match(text)
    if not match:
        return None
    data = match.groupdict()
    data['name'] = text
    return data


def find_latest_ticket(names):
    parsed = [item for item in (parse_ticket_folder(name) for name in names or []) if item]
    if not parsed:
        return None
    parsed.sort(key=lambda item: (item['date'], int(item['slot']), item['seq']))
    return parsed[-1]


def next_ticket_folder(existing_names, env, folder_code, owner, now=None, slot=None):
    moment = now or datetime.datetime.now()
    env_key = _clean_text(env).upper()
    code = _clean_text(folder_code)
    person = _clean_text(owner) or '未署名'
    slot_text = _clean_text(slot) or default_slot(moment)
    date_text = moment.strftime('%Y%m%d')
    prefix = f'{env_key}_{env_key}_{code}_{date_text}{slot_text}'
    used = set()
    for item in (parse_ticket_folder(name) for name in existing_names or []):
        if not item:
            continue
        if (
            item['env'] == env_key
            and item['code'] == code
            and item['date'] == date_text
            and item['slot'] == slot_text
        ):
            used.add(item['seq'])
    letter = 'A'
    while letter in used:
        letter = chr(ord(letter) + 1)
        if letter > 'Z':
            raise ValueError(f'{prefix} 当天场次序号已用尽。')
    return f'{prefix}{letter}-{person}'


def format_numbered_cell(values):
    items = [_clean_text(value) for value in (values or []) if _clean_text(value)]
    if not items:
        return ''
    if len(items) == 1:
        return items[0]
    return '  '.join(f'{index}.{text}' for index, text in enumerate(items, 1))


def yes_no(flag):
    return '是' if flag else '否'


def requirement_candidates_for_profile(requirements, profile):
    wanted = set(normalize_ticket_profile(profile).get('source_systems') or [])
    if not wanted:
        return list(requirements or [])
    result = []
    for item in requirements or []:
        names = requirement_systems(item)
        if not names or any(name in wanted for name in names):
            result.append(item)
    return result


def _header_map(headers):
    mapping = {}
    for index, raw in enumerate(headers or []):
        title = _clean_text(raw)
        if not title:
            continue
        for key, aliases in HEADER_ALIASES.items():
            if title in aliases and key not in mapping:
                mapping[key] = index
    return mapping


_NOTE_PREFIX_RE = re.compile(r'^(?:\d+\s*[、.)）]|注(?:\s*[:：]|$|[^a-zA-Z0-9]))')


def _looks_like_note(value):
    text = _clean_text(value)
    if not text:
        return False
    return bool(_NOTE_PREFIX_RE.match(text))


def _is_note_row_values(row_values, mapping):
    """判定该行是否为底部说明/注释行（如第 1 列写有「2、功能描述不一定是…」且需求编号为空）。"""
    code_col = mapping.get('需求编号')
    if code_col is not None and 0 <= code_col < len(row_values):
        code_text = _clean_text(row_values[code_col])
        if code_text and not _looks_like_note(code_text):
            return False
    non_empty = [(idx, _clean_text(val)) for idx, val in enumerate(row_values) if _clean_text(val)]
    if not non_empty:
        return False
    # 仅在有效文本较少（通常 1~2 列长说明）且首条为序号说明/「注」时判为注释行，避免误伤正常数据行。
    if len(non_empty) <= 2 and _looks_like_note(non_empty[0][1]):
        return True
    if code_col is not None and 0 <= code_col < len(row_values) and _looks_like_note(row_values[code_col]):
        return True
    return False


def _sheet_row_values(sheet, row):
    return [sheet.cell_value(row, col) for col in range(sheet.ncols)]


def locate_ticket_sheet(book):
    """定位含「需求编号 / 功能描述」表头的页签与表头行（兼容表头上方带图鉴/注意事项）。"""
    found = []
    for sheet in book.sheets():
        scan_limit = min(sheet.nrows, 80)
        for row in range(scan_limit):
            headers = [_clean_text(sheet.cell_value(row, col)) for col in range(sheet.ncols)]
            mapping = _header_map(headers)
            if '需求编号' in mapping and '功能描述' in mapping:
                name = str(getattr(sheet, 'name', '') or '')
                priority = 0 if ('程序清单' in name or '需求说明' in name) else 1
                found.append((priority, sheet, row, mapping))
                break
    if found:
        found.sort(key=lambda item: item[0])
        _, sheet, row, mapping = found[0]
        return sheet, row, mapping
    raise ValueError('签文档里找不到「需求编号 / 功能描述」表头，无法套用最新模板。')


def first_data_row(sheet, header_row, mapping):
    for row in range(header_row + 1, sheet.nrows):
        values = _sheet_row_values(sheet, row)
        if _is_note_row_values(values, mapping):
            return header_row + 1
        if any(_clean_text(values[col]) for col in mapping.values() if col < len(values)):
            return row
    return header_row + 1


def _first_note_row(sheet, data_row, mapping):
    for row in range(data_row, sheet.nrows):
        values = _sheet_row_values(sheet, row)
        if _is_note_row_values(values, mapping):
            return row
    return None


def detect_template_system_name(sheet, data_row, mapping):
    col = mapping.get('系统名')
    if col is None:
        return ''
    for row in range(data_row, sheet.nrows):
        values = _sheet_row_values(sheet, row)
        if _is_note_row_values(values, mapping):
            break
        if col < len(values):
            text = _clean_text(values[col])
            if text:
                return text
    return ''


def _get_xlwt_cell_xf(ws, row_idx, col_idx):
    rows = getattr(ws, '_Worksheet__rows', None)
    if not isinstance(rows, dict):
        return None
    row_obj = rows.get(row_idx)
    if row_obj is None:
        return None
    cells = getattr(row_obj, '_Row__cells', None)
    if not isinstance(cells, dict):
        return None
    cell = cells.get(col_idx)
    return getattr(cell, 'xf_idx', None) if cell is not None else None


def _write_xlwt_preserving_style(ws, row_idx, col_idx, value, fallback_xf=None, *, force_xf=None):
    if value is None:
        value = ''
    xf_idx = force_xf if force_xf is not None else _get_xlwt_cell_xf(ws, row_idx, col_idx)
    if xf_idx is None:
        xf_idx = fallback_xf
    ws.write(row_idx, col_idx, value)
    if xf_idx is not None:
        rows = getattr(ws, '_Worksheet__rows', None)
        row_obj = rows.get(row_idx) if isinstance(rows, dict) else None
        cells = getattr(row_obj, '_Row__cells', None) if row_obj is not None else None
        cell = cells.get(col_idx) if isinstance(cells, dict) else None
        if cell is not None and hasattr(cell, 'xf_idx'):
            cell.xf_idx = xf_idx


def _copy_xlwt_row_height(ws, src_row, dst_row):
    rows = getattr(ws, '_Worksheet__rows', None)
    if not isinstance(rows, dict):
        return
    src = rows.get(src_row)
    dst = rows.get(dst_row)
    if src is None or dst is None:
        return
    if getattr(src, 'height_mismatch', 0):
        dst.height_mismatch = src.height_mismatch
        dst.height = src.height


def _shift_xlwt_note_rows(sheet, ws, note_start, shift):
    """当勾选需求数超过数据区空位数时，将底部注释行整体下移，避免覆盖注释。"""
    if shift <= 0 or note_start is None or note_start >= sheet.nrows:
        return
    snapshot = []
    for r in range(note_start, sheet.nrows):
        row_cells = []
        for c in range(sheet.ncols):
            val = sheet.cell_value(r, c)
            xf = _get_xlwt_cell_xf(ws, r, c)
            if val != '' or xf is not None:
                row_cells.append((c, val, xf))
        snapshot.append((r, row_cells))
    # 清空原注释区域文本，保留样式给下方数据行或空白行
    for r, row_cells in snapshot:
        for c, _val, xf in row_cells:
            _write_xlwt_preserving_style(ws, r, c, '', fallback_xf=xf)
    # 写入下移后的注释行
    for r, row_cells in snapshot:
        dst_r = r + shift
        for c, val, xf in row_cells:
            _write_xlwt_preserving_style(ws, dst_r, c, val, fallback_xf=xf)
        _copy_xlwt_row_height(ws, r, dst_r)
    # 同步下移注释区的合并单元格
    merged = getattr(ws, 'merged_cells', None)
    if isinstance(merged, list):
        updated = []
        for r1, r2, c1, c2 in merged:
            if r1 >= note_start:
                updated.append((r1 + shift, r2 + shift, c1, c2))
            else:
                updated.append((r1, r2, c1, c2))
        ws.merged_cells = updated


def _normalize_row_payloads(values, default_system):
    if isinstance(values, dict):
        raw_rows = [values]
    elif isinstance(values, (list, tuple)):
        raw_rows = [item for item in values if isinstance(item, dict)]
    else:
        raw_rows = []
    if not raw_rows:
        raw_rows = [{}]
    normalized = []
    for index, raw in enumerate(raw_rows, 1):
        row = dict(raw)
        if not row.get('系统名') and default_system:
            row['系统名'] = default_system
        if row.get('序号') in (None, ''):
            row['序号'] = index
        row.setdefault('标签名称', '')
        row.setdefault('上线时间', '')
        row.setdefault('文件个数', '')
        row.setdefault('升级环境地址', '')
        normalized.append(row)
    return normalized


def _fill_ticket_xlsx(source_xlsx, target_xlsx, values):
    """兼容 .xlsx 模板：一需求一行写入、清理旧签残留行、保留样式与底部注释。"""
    from copy import copy as copy_style
    import openpyxl

    wb = openpyxl.load_workbook(source_xlsx)
    found = []
    for ws in wb.worksheets:
        max_scan = min(ws.max_row or 0, 80)
        max_col = ws.max_column or 0
        for row in range(1, max_scan + 1):
            headers = [_clean_text(ws.cell(row, col).value) for col in range(1, max_col + 1)]
            mapping = _header_map(headers)
            if '需求编号' in mapping and '功能描述' in mapping:
                # openpyxl 列号从 1 开始
                one_based = {key: col + 1 for key, col in mapping.items()}
                priority = 0 if ('程序清单' in ws.title or '需求说明' in ws.title) else 1
                found.append((priority, ws, row, one_based))
                break
    if not found:
        raise ValueError('签文档里找不到「需求编号 / 功能描述」表头，无法套用最新模板。')
    found.sort(key=lambda item: item[0])
    _, ws, header_row, mapping = found[0]
    zero_mapping = {key: col - 1 for key, col in mapping.items()}
    max_col = max(ws.max_column or 0, max(mapping.values()))

    def _xlsx_row_vals(r):
        return [ws.cell(r, c).value for c in range(1, max_col + 1)]

    data_row = header_row + 1
    for r in range(header_row + 1, (ws.max_row or header_row) + 1):
        vals = _xlsx_row_vals(r)
        if _is_note_row_values(vals, zero_mapping):
            break
        if any(_clean_text(vals[c - 1]) for c in mapping.values() if c <= len(vals)):
            data_row = r
            break

    note_row = None
    for r in range(data_row, (ws.max_row or data_row) + 1):
        if _is_note_row_values(_xlsx_row_vals(r), zero_mapping):
            note_row = r
            break

    default_system = ''
    sys_col = mapping.get('系统名')
    if sys_col is not None:
        end_r = note_row if note_row is not None else (ws.max_row or data_row) + 1
        for r in range(data_row, end_r):
            text = _clean_text(ws.cell(r, sys_col).value)
            if text:
                default_system = text
                break

    rows = _normalize_row_payloads(values, default_system)
    original_note_row = note_row
    if note_row is not None:
        available = note_row - data_row
        if len(rows) > available:
            shift = len(rows) - available
            shifted_merges = []
            for rng in list(ws.merged_cells.ranges):
                if rng.min_row >= note_row:
                    shifted_merges.append((rng.min_row + shift, rng.min_col, rng.max_row + shift, rng.max_col))
                    ws.unmerge_cells(str(rng))
            ws.insert_rows(note_row, amount=shift)
            for r1, c1, r2, c2 in shifted_merges:
                ws.merge_cells(start_row=r1, start_column=c1, end_row=r2, end_column=c2)
            note_row += shift

    template_styles = {}
    for c in range(1, max_col + 1):
        src_cell = ws.cell(data_row, c)
        template_styles[c] = copy_style(src_cell._style) if src_cell.has_style else None
    src_height = ws.row_dimensions[data_row].height

    clear_end = (note_row - 1) if note_row is not None else max(ws.max_row or data_row, data_row + len(rows) - 1)
    for offset, row_payload in enumerate(rows):
        target_r = data_row + offset
        if src_height is not None:
            ws.row_dimensions[target_r].height = src_height
        force_template_style = original_note_row is not None and target_r >= original_note_row
        for c in mapping.values():
            cell = ws.cell(target_r, c)
            if (force_template_style or not cell.has_style) and template_styles.get(c) is not None:
                cell._style = copy_style(template_styles[c])
        for key, col in mapping.items():
            if key not in row_payload:
                continue
            val = row_payload[key]
            if isinstance(val, bool):
                val = yes_no(val)
            ws.cell(target_r, col).value = val

    for stale_r in range(data_row + len(rows), clear_end + 1):
        for col in mapping.values():
            ws.cell(stale_r, col).value = None

    os.makedirs(os.path.dirname(os.path.abspath(target_xlsx)), exist_ok=True)
    wb.save(target_xlsx)
    return target_xlsx


def fill_ticket_xls(source_xls, target_xls, values):
    """按表头写入多行需求数据（一需求一行），清空旧签残留行，保留样式、底部注释与其它页签。"""
    if str(source_xls or '').lower().endswith('.xlsx') and str(target_xls or '').lower().endswith('.xlsx'):
        return _fill_ticket_xlsx(source_xls, target_xls, values)

    import xlrd
    from xlutils.copy import copy as copy_xls

    book = xlrd.open_workbook(source_xls, formatting_info=True)
    _sanitize_xlrd_book_for_xlwt(book)
    sheet, header_row, mapping = locate_ticket_sheet(book)
    data_row = first_data_row(sheet, header_row, mapping)
    note_row = _first_note_row(sheet, data_row, mapping)
    default_system = detect_template_system_name(sheet, data_row, mapping)
    rows = _normalize_row_payloads(values, default_system)

    writable = copy_xls(book)
    out = writable.get_sheet(sheet.number)

    # 预先采样第 1 数据行的列样式，用于超出旧行数的追加行及清空旧行时保边框
    template_xfs = {col: _get_xlwt_cell_xf(out, data_row, col) for col in mapping.values()}
    original_note_row = note_row
    if note_row is not None:
        available = note_row - data_row
        if len(rows) > available:
            shift = len(rows) - available
            _shift_xlwt_note_rows(sheet, out, note_row, shift)
            note_row += shift

    clear_end = (note_row - 1) if note_row is not None else max(sheet.nrows - 1, data_row + len(rows) - 1)

    for offset, row_payload in enumerate(rows):
        target_r = data_row + offset
        reclaimed = original_note_row is not None and target_r >= original_note_row
        for key, column in mapping.items():
            if key not in row_payload:
                continue
            value = row_payload[key]
            if isinstance(value, bool):
                value = yes_no(value)
            _write_xlwt_preserving_style(
                out, target_r, column, value,
                fallback_xf=template_xfs.get(column),
                force_xf=template_xfs.get(column) if reclaimed else None,
            )
        if offset > 0:
            _copy_xlwt_row_height(out, data_row, target_r)

    # 清空旧模板遗留的多余数据行（仅清数据列文本，保留边框样式与底部注释行）
    for stale_r in range(data_row + len(rows), clear_end + 1):
        for column in mapping.values():
            _write_xlwt_preserving_style(
                out, stale_r, column, '', fallback_xf=template_xfs.get(column),
            )

    os.makedirs(os.path.dirname(os.path.abspath(target_xls)), exist_ok=True)
    writable.save(target_xls)
    return target_xls


def find_ticket_xls(root):
    matches = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            if name.lower().endswith(('.xls', '.xlsx')):
                matches.append(os.path.join(dirpath, name))
    if not matches:
        return None
    preferred = [path for path in matches if '发布单' in os.path.basename(path)]
    return (preferred or matches)[0]


def build_ticket_rows(requirements, *, owner, host='', program_list='', remark='', has_jar=False, has_sql=None):
    """按「一需求一行」（方式 B）构造提签数据行列表。"""
    items = list(requirements or [])
    if has_sql is None:
        has_sql = False
    clean_owner = _clean_text(owner)
    clean_program = _clean_text(program_list)
    clean_remark = _clean_text(remark)
    jar_text = yes_no(has_jar)
    sql_text = yes_no(has_sql)
    rows = []
    for index, item in enumerate(items, 1):
        code = _clean_text(requirement_codes_display(item, sep=' / ') or item.get('title'))
        title = _clean_text(item.get('title') or requirement_codes_display(item, sep=' / '))
        rows.append({
            '序号': index,
            '标签名称': '',
            '上线时间': '',
            '需求编号': code,
            '功能描述': title,
            '责任人': clean_owner,
            '升级环境地址': '',
            '程序清单': clean_program,
            '备注': clean_remark,
            '是否有jar包': jar_text,
            '是否有SQL': sql_text,
            '文件个数': '',
        })
    return rows


def build_ticket_payload(requirements, *, owner, host='', program_list='', remark='', has_jar=False, has_sql=None):
    items = list(requirements or [])
    codes = [requirement_codes_display(item, sep=' / ') or item.get('title') or '' for item in items]
    titles = [item.get('title') or requirement_codes_display(item, sep=' / ') or '' for item in items]
    if has_sql is None:
        has_sql = False
    return {
        '标签名称': '',
        '上线时间': '',
        '需求编号': format_numbered_cell(codes),
        '功能描述': format_numbered_cell(titles),
        '责任人': _clean_text(owner),
        '升级环境地址': '',
        '程序清单': _clean_text(program_list),
        '备注': _clean_text(remark),
        '是否有jar包': yes_no(has_jar),
        '是否有SQL': yes_no(has_sql),
        '文件个数': '',
    }


class TicketSubmitError(ValueError):
    pass


def submit_ticket(
    profile,
    env,
    requirements,
    *,
    owner=None,
    slot=None,
    host=None,
    program_list='',
    remark='',
    has_jar=False,
    has_sql=None,
    now=None,
    seed_xls='',
    svn_ops=None,
):
    """生成签目录并提交到 SVN。svn_ops 可注入以便单测。"""
    from tools.svn_workspace import (
        join_svn_url, svn_export, svn_import, svn_list, svn_mkdir_remote, validate_svn_url,
    )

    ops = svn_ops or {
        'list': svn_list,
        'export': svn_export,
        'mkdir': svn_mkdir_remote,
        'import': svn_import,
        'validate': validate_svn_url,
    }
    profile = normalize_ticket_profile(profile)
    env_key = _clean_text(env).upper()
    if env_key not in TICKET_ENVS:
        raise TicketSubmitError('环境只能是 SIT / INT / UAT。')
    env_conf = profile['envs'].get(env_key) or {}
    svn_url = _clean_text(env_conf.get('svn_url'))
    if not svn_url:
        raise TicketSubmitError(f'还没有配置「{profile["name"]} / {env_key}」的提签 SVN 地址。')
    items = list(requirements or [])
    if not items:
        raise TicketSubmitError('请至少选择一条需求。')
    person = _clean_text(owner) or profile.get('owner_default') or '李浩鹏'
    moment = now or datetime.datetime.now()
    slot_text = _clean_text(slot) or default_slot(moment)
    year = moment.strftime('%Y')
    year_url = join_svn_url(ops['validate'](svn_url), year)
    try:
        existing = ops['list'](year_url)
    except Exception:
        existing = []
        try:
            ops['mkdir'](year_url, f'创建 {year} 提签目录')
        except Exception:
            pass
    folder_name = next_ticket_folder(
        existing, env_key, profile['folder_code'], person, now=moment, slot=slot_text,
    )
    latest = find_latest_ticket(existing)
    seed = _clean_text(seed_xls) or profile.get('seed_xls')
    work = tempfile.mkdtemp(prefix='pengtools-ticket-')
    try:
        template_xls = _resolve_template_xls(ops, year_url, latest, seed, work)
        rows = build_ticket_rows(
            items,
            owner=person,
            host=host if host is not None else env_conf.get('host', ''),
            program_list=program_list,
            remark=remark,
            has_jar=has_jar,
            has_sql=has_sql,
        )
        rel_dir, xls_name = _template_layout(template_xls, latest['name'] if latest else '')
        ticket_root = os.path.join(work, folder_name)
        xls_dir = os.path.join(ticket_root, rel_dir) if rel_dir else ticket_root
        os.makedirs(xls_dir, exist_ok=True)
        target_xls = os.path.join(xls_dir, xls_name)
        fill_ticket_xls(template_xls, target_xls, rows)
        dest_url = join_svn_url(year_url, folder_name)
        imported = ops['import'](ticket_root, dest_url, f'一键提签 {folder_name}')
        keep = os.path.join(tempfile.mkdtemp(prefix='pengtools-ticket-keep-'), os.path.basename(target_xls))
        shutil.copy2(target_xls, keep)
        return {
            'folder': folder_name,
            'url': dest_url,
            'xls': keep,
            'output': imported.get('output', '') if isinstance(imported, dict) else '',
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _resolve_template_xls(ops, year_url, latest, seed, work):
    from tools.svn_workspace import join_svn_url
    if latest:
        ticket_url = join_svn_url(year_url, latest['name'])
        export_dir = os.path.join(work, '_latest')
        ops['export'](ticket_url, export_dir)
        found = find_ticket_xls(export_dir)
        if found:
            return found
    if seed and os.path.isfile(seed):
        return seed
    raise TicketSubmitError('该环境还没有历史签。请在配置里指定一份种子 xls，或先在 SVN 上放一份模板签。')


def _template_layout(template_xls, latest_folder_name):
    name = os.path.basename(template_xls)
    parent = os.path.basename(os.path.dirname(template_xls))
    if latest_folder_name and parent and parent != latest_folder_name and parent != '_latest':
        return parent, name
    if parent in ('升级路径', '升级清单'):
        return parent, name
    return '', name


def _sanitize_xlrd_book_for_xlwt(book):
    """修复 xlrd 读取中文内置格式（CJK 日期格式等）时 format_str=None，导致 xlwt 保存报 bytes.decode(None) 的兼容性问题。"""
    import xlrd
    fdt = getattr(xlrd.formatting, 'FDT', 1)
    ftx = getattr(xlrd.formatting, 'FTX', 4)
    for fmt in (getattr(book, 'format_map', None) or {}).values():
        raw_fmt = getattr(fmt, 'format_str', None)
        if raw_fmt is None:
            ty = getattr(fmt, 'type', 0)
            if ty == fdt:
                fmt.format_str = 'yyyy-mm-dd'
            elif ty == ftx:
                fmt.format_str = '@'
            else:
                fmt.format_str = 'General'
        elif isinstance(raw_fmt, bytes):
            fmt.format_str = raw_fmt.decode('utf-8', errors='replace')
    for font in (getattr(book, 'font_list', None) or ()):
        raw_name = getattr(font, 'name', None)
        if raw_name is None:
            font.name = 'Arial'
        elif isinstance(raw_name, bytes):
            font.name = raw_name.decode('utf-8', errors='replace')
