# -*- coding: utf-8 -*-
"""JSON 结构化对比纯逻辑：路径级差异 + 行号映射 + 行内字符级高亮，与 Qt 解耦便于单测。"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from difflib import SequenceMatcher
import json
from typing import Any

from tools.json_viewer import json_path_child, json_type_name, node_value_text, parse_json_text


class JsonDiffError(ValueError):
    """JSON 对比输入解析错误（标注来自左侧还是右侧）。"""

    def __init__(self, side: str, message: str):
        super().__init__(message)
        self.side = side  # 'left' | 'right'


@dataclass(frozen=True)
class JsonDiffEntry:
    path: str
    kind: str  # 'changed' | 'type_changed' | 'added' | 'removed'
    left_value: Any
    right_value: Any
    left_type: str
    right_type: str
    left_line: int       # 1-based; 0 表示该侧无对应行
    right_line: int      # 1-based; 0 表示该侧无对应行
    left_end_line: int   # 1-based 结束行（含）
    right_end_line: int  # 1-based 结束行（含）


@dataclass
class JsonDiffResult:
    left_formatted: str
    right_formatted: str
    entries: list[JsonDiffEntry] = field(default_factory=list)
    left_line_status: dict[int, str] = field(default_factory=dict)
    right_line_status: dict[int, str] = field(default_factory=dict)
    left_inline_spans: dict[int, list[tuple[int, int]]] = field(default_factory=dict)
    right_inline_spans: dict[int, list[tuple[int, int]]] = field(default_factory=dict)

    @property
    def is_equal(self) -> bool:
        return not self.entries

    def counts(self) -> dict[str, int]:
        changed = sum(1 for e in self.entries if e.kind == 'changed')
        type_changed = sum(1 for e in self.entries if e.kind == 'type_changed')
        added = sum(1 for e in self.entries if e.kind == 'added')
        removed = sum(1 for e in self.entries if e.kind == 'removed')
        return {
            'total': len(self.entries),
            'changed': changed,
            'type_changed': type_changed,
            'modified': changed + type_changed,
            'added': added,
            'removed': removed,
        }


def _canonical_sort_key(value: Any) -> tuple:
    """数组无序比较时的稳定排序键。"""
    if isinstance(value, dict):
        return 'object', tuple((key, _canonical_sort_key(value[key])) for key in sorted(value))
    if isinstance(value, list):
        return 'array', tuple(map(_canonical_sort_key, value))
    return json_type_name(value), value


def _normalize_for_compare(value: Any, *, ignore_array_order: bool) -> Any:
    if isinstance(value, dict):
        return {k: _normalize_for_compare(v, ignore_array_order=ignore_array_order) for k, v in value.items()}
    if isinstance(value, list):
        items = [_normalize_for_compare(v, ignore_array_order=ignore_array_order) for v in value]
        if ignore_array_order:
            items.sort(key=_canonical_sort_key)
        return items
    return value


def _encode_scalar(value: Any) -> str:
    if isinstance(value, Decimal):
        return str(value)
    return json.dumps(value, ensure_ascii=False).replace('\u2028', '\\u2028').replace('\u2029', '\\u2029')


def format_json_with_paths(
    data: Any,
    *,
    indent: int = 2,
    sort_keys: bool = True,
) -> tuple[str, dict[str, tuple[int, int]]]:
    """美化 JSON 并返回每个 JSONPath 精确对应的 1-based (start_line, end_line)。"""
    lines: list[str] = []
    path_lines: dict[str, tuple[int, int]] = {}
    unit = ' ' * max(1, int(indent))

    def _emit(val: Any, path: str, level: int, key_prefix: str, trailing_comma: str) -> None:
        pad = unit * level
        start_line = len(lines) + 1
        if isinstance(val, dict):
            keys = sorted(val.keys()) if sort_keys else list(val.keys())
            if not keys:
                lines.append(f'{pad}{key_prefix}{{}}{trailing_comma}')
                path_lines[path] = (start_line, start_line)
                return
            lines.append(f'{pad}{key_prefix}{{')
            last_idx = len(keys) - 1
            for idx, k in enumerate(keys):
                child_path = json_path_child(path, k)
                k_enc = _encode_scalar(str(k))
                comma = ',' if idx < last_idx else ''
                _emit(val[k], child_path, level + 1, f'{k_enc}: ', comma)
            lines.append(f'{pad}}}{trailing_comma}')
            path_lines[path] = (start_line, len(lines))
            return

        if isinstance(val, list):
            if not val:
                lines.append(f'{pad}{key_prefix}[]{trailing_comma}')
                path_lines[path] = (start_line, start_line)
                return
            lines.append(f'{pad}{key_prefix}[')
            last_idx = len(val) - 1
            for idx, item in enumerate(val):
                child_path = json_path_child(path, idx)
                comma = ',' if idx < last_idx else ''
                _emit(item, child_path, level + 1, '', comma)
            lines.append(f'{pad}]{trailing_comma}')
            path_lines[path] = (start_line, len(lines))
            return

        lines.append(f'{pad}{key_prefix}{_encode_scalar(val)}{trailing_comma}')
        path_lines[path] = (start_line, start_line)

    _emit(data, '$', 0, '', '')
    return '\n'.join(lines), path_lines


def _loose_scalar_key(value: Any) -> tuple[str, Any]:
    """忽略类型差异时的宽松标量比较键（如 "100" 与 100 视为一致，null 仍独立）。"""
    if value is None:
        return ('null', None)
    if isinstance(value, bool):
        return ('scalar', 'true' if value else 'false')
    if isinstance(value, Decimal):
        if value == value.to_integral_value() and value.adjusted() < 1000:
            return ('scalar', str(int(value)))
        return ('scalar', str(value))
    if isinstance(value, (int, float)):
        if isinstance(value, float) and value.is_integer():
            return ('scalar', str(int(value)))
        return ('scalar', str(value))
    if isinstance(value, str):
        return ('scalar', value.strip())
    return ('other', value)


def _scalars_equal(left: Any, right: Any, *, ignore_type_diff: bool) -> tuple[bool, bool]:
    """返回 (is_equal, is_type_changed)。严格区分 bool 与 int（Python 中 True == 1）。"""
    lt = json_type_name(left)
    rt = json_type_name(right)
    if lt == rt:
        return (left == right, False)
    if ignore_type_diff:
        if _loose_scalar_key(left) == _loose_scalar_key(right):
            return (True, False)
        return (False, False)
    return (False, True)


def _inline_diff_spans(left_line: str, right_line: str) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    """计算两行文本间的行内差异字符区间，用于精准高亮值差异。"""
    if not left_line or not right_line or len(left_line) > 4000 or len(right_line) > 4000:
        return ([], [])
    # 优先对齐 ": " 之后的 value 部分，避免误把 key 或缩进标成差异
    l_colon = left_line.find(': ')
    r_colon = right_line.find(': ')
    if l_colon > 0 and r_colon > 0 and left_line[:l_colon] == right_line[:r_colon]:
        l_off = l_colon + 2
        r_off = r_colon + 2
        l_seg = left_line[l_off:].rstrip(',')
        r_seg = right_line[r_off:].rstrip(',')
        if l_seg != r_seg:
            return ([(l_off, l_off + len(l_seg))], [(r_off, r_off + len(r_seg))])
    matcher = SequenceMatcher(None, left_line, right_line, autojunk=False)
    l_spans: list[tuple[int, int]] = []
    r_spans: list[tuple[int, int]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == 'equal':
            continue
        if i2 > i1:
            l_spans.append((i1, i2))
        if j2 > j1:
            r_spans.append((j1, j2))
    return (l_spans, r_spans)


def _mark_lines(target: dict[int, str], start_line: int, end_line: int, status: str) -> None:
    if start_line <= 0:
        return
    for ln in range(start_line, max(start_line, end_line) + 1):
        target.setdefault(ln, status)


def compare_json_texts(
    left_text: str,
    right_text: str,
    *,
    ignore_key_order: bool = True,
    ignore_array_order: bool = False,
    ignore_type_diff: bool = False,
    indent: int = 2,
) -> JsonDiffResult:
    """解析并对比两份 JSON，返回格式化文本、结构化差异表及行/行内高亮元数据。"""
    try:
        left_data = parse_json_text(left_text, exact_numbers=True, reject_duplicates=True)
    except ValueError as exc:
        raise JsonDiffError('left', f'左侧 {exc}') from exc
    try:
        right_data = parse_json_text(right_text, exact_numbers=True, reject_duplicates=True)
    except ValueError as exc:
        raise JsonDiffError('right', f'右侧 {exc}') from exc

    if ignore_array_order:
        left_data = _normalize_for_compare(left_data, ignore_array_order=True)
        right_data = _normalize_for_compare(right_data, ignore_array_order=True)

    left_fmt, left_map = format_json_with_paths(left_data, indent=indent, sort_keys=ignore_key_order)
    right_fmt, right_map = format_json_with_paths(right_data, indent=indent, sort_keys=ignore_key_order)
    left_lines = left_fmt.splitlines()
    right_lines = right_fmt.splitlines()

    entries: list[JsonDiffEntry] = []
    left_line_status: dict[int, str] = {}
    right_line_status: dict[int, str] = {}
    left_inline_spans: dict[int, list[tuple[int, int]]] = {}
    right_inline_spans: dict[int, list[tuple[int, int]]] = {}

    def _span(pmap: dict[str, tuple[int, int]], path: str) -> tuple[int, int]:
        return pmap.get(path, (0, 0))

    def _add_entry(path: str, kind: str, lval: Any, rval: Any, ltype: str, rtype: str) -> None:
        ls, le = _span(left_map, path)
        rs, re_ = _span(right_map, path)
        # 缺失侧回退定位到最近存在的父路径，点击差异项时另一侧也能同步滚动到上下文位置
        parent_anchor_l = ls
        parent_anchor_r = rs
        if ls == 0:
            parent_anchor_l = _nearest_parent_line(left_map, path)
        if rs == 0:
            parent_anchor_r = _nearest_parent_line(right_map, path)
        entries.append(JsonDiffEntry(
            path=path,
            kind=kind,
            left_value=lval,
            right_value=rval,
            left_type=ltype,
            right_type=rtype,
            left_line=ls if ls > 0 else parent_anchor_l,
            right_line=rs if rs > 0 else parent_anchor_r,
            left_end_line=le if le > 0 else parent_anchor_l,
            right_end_line=re_ if re_ > 0 else parent_anchor_r,
        ))
        if kind == 'removed':
            _mark_lines(left_line_status, ls, le, 'removed')
        elif kind == 'added':
            _mark_lines(right_line_status, rs, re_, 'added')
        else:
            _mark_lines(left_line_status, ls, le, kind)
            _mark_lines(right_line_status, rs, re_, kind)
            if ls > 0 and ls == le and rs > 0 and rs == re_:
                if ls <= len(left_lines) and rs <= len(right_lines):
                    lsp, rsp = _inline_diff_spans(left_lines[ls - 1], right_lines[rs - 1])
                    if lsp:
                        left_inline_spans[ls] = lsp
                    if rsp:
                        right_inline_spans[rs] = rsp

    def _walk(lv: Any, rv: Any, path: str) -> None:
        lt = json_type_name(lv)
        rt = json_type_name(rv)
        if isinstance(lv, dict) and isinstance(rv, dict):
            keys = sorted(set(lv.keys()) | set(rv.keys())) if ignore_key_order else list(dict.fromkeys([*lv.keys(), *rv.keys()]))
            for k in keys:
                child_path = json_path_child(path, k)
                in_l = k in lv
                in_r = k in rv
                if in_l and not in_r:
                    _add_entry(child_path, 'removed', lv[k], None, json_type_name(lv[k]), '')
                elif in_r and not in_l:
                    _add_entry(child_path, 'added', None, rv[k], '', json_type_name(rv[k]))
                else:
                    _walk(lv[k], rv[k], child_path)
            return

        if isinstance(lv, list) and isinstance(rv, list):
            max_len = max(len(lv), len(rv))
            for idx in range(max_len):
                child_path = json_path_child(path, idx)
                if idx >= len(rv):
                    _add_entry(child_path, 'removed', lv[idx], None, json_type_name(lv[idx]), '')
                elif idx >= len(lv):
                    _add_entry(child_path, 'added', None, rv[idx], '', json_type_name(rv[idx]))
                else:
                    _walk(lv[idx], rv[idx], child_path)
            return

        if isinstance(lv, (dict, list)) or isinstance(rv, (dict, list)):
            _add_entry(path, 'type_changed', lv, rv, lt, rt)
            return

        is_eq, is_type_diff = _scalars_equal(lv, rv, ignore_type_diff=ignore_type_diff)
        if not is_eq:
            _add_entry(path, 'type_changed' if is_type_diff else 'changed', lv, rv, lt, rt)

    _walk(left_data, right_data, '$')
    return JsonDiffResult(
        left_formatted=left_fmt,
        right_formatted=right_fmt,
        entries=entries,
        left_line_status=left_line_status,
        right_line_status=right_line_status,
        left_inline_spans=left_inline_spans,
        right_inline_spans=right_inline_spans,
    )


def _nearest_parent_line(pmap: dict[str, tuple[int, int]], path: str) -> int:
    """回溯寻找路径在另一侧最接近的父容器起始行，便于双栏联动定位。"""
    cur = path
    while cur and cur != '$':
        if cur.endswith(']'):
            cut = cur.rfind('[')
            cur = cur[:cut] if cut > 0 else '$'
        else:
            cut = cur.rfind('.')
            cur = cur[:cut] if cut > 0 else '$'
        if cur in pmap:
            return pmap[cur][0]
    return pmap.get('$', (1, 1))[0]


def format_value_preview(value: Any, max_len: int = 120) -> str:
    if value is None:
        return 'null'
    if isinstance(value, (list, dict)):
        text = ' '.join(line.strip() for line in format_json_with_paths(value, sort_keys=False)[0].split('\n'))
    else:
        text = str(value) if isinstance(value, Decimal) else node_value_text(value)
    if len(text) > max_len:
        return text[:max_len] + '…'
    return text


def format_diff_report(result: JsonDiffResult, *, language: str = 'zh') -> str:
    """生成可直接粘贴到缺陷单/群聊的差异摘要文本。"""
    zh = language == 'zh'
    counts = result.counts()
    if result.is_equal:
        return 'JSON 对比结果：完全一致（0 处差异）' if zh else 'JSON Diff: Identical (0 differences)'
    header = (
        f"JSON 对比共发现 {counts['total']} 处差异"
        f"（修改 {counts['changed']} · 类型不同 {counts['type_changed']} · 仅右侧新增 {counts['added']} · 仅左侧删除 {counts['removed']}）"
        if zh else
        f"JSON Diff found {counts['total']} difference(s) "
        f"(changed {counts['changed']}, type {counts['type_changed']}, added {counts['added']}, removed {counts['removed']})"
    )
    kind_labels = {
        'changed': '值不一致' if zh else 'CHANGED',
        'type_changed': '类型不同' if zh else 'TYPE',
        'added': '仅右侧新增' if zh else 'ADDED',
        'removed': '仅左侧删除' if zh else 'REMOVED',
    }
    lines = [header, '']
    for idx, entry in enumerate(result.entries, 1):
        tag = kind_labels.get(entry.kind, entry.kind)
        if entry.kind == 'added':
            detail = f"+ {format_value_preview(entry.right_value, 180)}"
        elif entry.kind == 'removed':
            detail = f"- {format_value_preview(entry.left_value, 180)}"
        else:
            detail = (
                f"{format_value_preview(entry.left_value, 120)} ({entry.left_type}) "
                f"→ {format_value_preview(entry.right_value, 120)} ({entry.right_type})"
            )
        lines.append(f"{idx}. [{tag}] {entry.path} (L{entry.left_line} ↔ R{entry.right_line}): {detail}")
    return '\n'.join(lines)
