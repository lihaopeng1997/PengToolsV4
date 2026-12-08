# -*- coding: utf-8 -*-
"""XML 结构化对比纯逻辑：XPath 差异 + 行号映射 + 行内值高亮，与 Qt 解耦便于单测。"""
from __future__ import annotations

from dataclasses import dataclass, field
from difflib import SequenceMatcher
from xml.dom import Node, minidom

from tools.xml_formatter import (
    _child_sort_key,
    _element_attrs,
    _serialize_inline,
    _significant_children,
    format_xml_with_tree,
    infer_xml_scalar_kind,
    parse_xml_dom,
)


class XmlDiffError(ValueError):
    """XML 对比输入解析错误（标注来自左侧还是右侧）。"""

    def __init__(self, side: str, message: str):
        super().__init__(message)
        self.side = side  # 'left' | 'right'


@dataclass(frozen=True)
class XmlDiffEntry:
    xpath: str
    kind: str  # 'changed' | 'type_changed' | 'added' | 'removed'
    left_value: str
    right_value: str
    left_type: str
    right_type: str
    left_line: int       # 1-based; 0 表示无对应行
    right_line: int      # 1-based; 0 表示无对应行
    left_end_line: int   # 1-based 结束行（含）
    right_end_line: int  # 1-based 结束行（含）


@dataclass
class XmlDiffResult:
    left_formatted: str
    right_formatted: str
    entries: list[XmlDiffEntry] = field(default_factory=list)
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


def _root_element(doc: minidom.Document) -> minidom.Element | None:
    for child in doc.childNodes:
        if child.nodeType == Node.ELEMENT_NODE:
            return child
    return None


def _leaf_text(elem: minidom.Element, *, ignore_whitespace: bool) -> tuple[str, str]:
    """若元素仅包含文本或单一 CDATA（无子元素），返回 (kind, text)；有子元素返回 ('element', '')。"""
    children = _significant_children(elem)
    if not children:
        return ('empty', '')
    if all(c.nodeType == Node.TEXT_NODE for c in children):
        raw = ''.join(c.data or '' for c in children)
        val = raw.strip() if ignore_whitespace else raw
        return (infer_xml_scalar_kind(val), val)
    if len(children) == 1 and children[0].nodeType == Node.CDATA_SECTION_NODE:
        raw = children[0].data or ''
        val = raw.strip() if ignore_whitespace else raw
        return ('cdata', val)
    has_elem = any(c.nodeType == Node.ELEMENT_NODE for c in children)
    if not has_elem:
        raw = ''.join((c.data or '') for c in children if hasattr(c, 'data'))
        val = raw.strip() if ignore_whitespace else raw
        return (infer_xml_scalar_kind(val), val)
    return ('element', '')


def _child_elements(elem: minidom.Element, *, sort_children: bool) -> list[minidom.Element]:
    elems = [c for c in _significant_children(elem) if c.nodeType == Node.ELEMENT_NODE]
    if sort_children:
        elems.sort(key=_child_sort_key)
    return elems


def _inline_diff_spans(left_line: str, right_line: str) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    """计算两行 XML 文本间的行内差异区间（优先聚焦标签正文或属性值）。"""
    if not left_line or not right_line or len(left_line) > 4000 or len(right_line) > 4000:
        return ([], [])
    # 同名叶节点 <Tag ...>LEFT</Tag> vs <Tag ...>RIGHT</Tag> 优先精确高亮正文区间
    l_gt = left_line.find('>')
    l_lt = left_line.rfind('</')
    r_gt = right_line.find('>')
    r_lt = right_line.rfind('</')
    if (
        l_gt > 0 and l_lt > l_gt and r_gt > 0 and r_lt > r_gt
        and left_line[:l_gt + 1] == right_line[:r_gt + 1]
        and left_line[l_lt:] == right_line[r_lt:]
    ):
        l_body = left_line[l_gt + 1:l_lt]
        r_body = right_line[r_gt + 1:r_lt]
        if l_body != r_body:
            return (
                [(l_gt + 1, l_lt)] if l_lt > l_gt + 1 else [],
                [(r_gt + 1, r_lt)] if r_lt > r_gt + 1 else [],
            )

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


def _nearest_parent_line(pmap: dict[str, tuple[int, int]], xpath: str) -> int:
    cur = xpath
    while cur and '/' in cur:
        cur = cur.rsplit('/', 1)[0]
        if cur in pmap:
            return pmap[cur][0]
    for span in pmap.values():
        return span[0]
    return 1


def _element_summary(elem: minidom.Element) -> str:
    text = _serialize_inline(elem, sort_attrs=True)
    return text[:180] + '…' if len(text) > 180 else text


def compare_xml_texts(
    left_text: str,
    right_text: str,
    *,
    ignore_attr_order: bool = True,
    ignore_child_order: bool = False,
    ignore_whitespace: bool = True,
    indent: str = '  ',
) -> XmlDiffResult:
    """解析并结构化对比两份 XML，返回美化文本、XPath 差异明细及行/行内高亮元数据。"""
    try:
        left_fmt, _lroot, left_map, _ = format_xml_with_tree(
            left_text,
            indent=indent,
            sort_attrs=ignore_attr_order,
            sort_children=ignore_child_order,
            preserve_leaf_whitespace=not ignore_whitespace,
            node_limit=1,
        )
        left_doc, _ = parse_xml_dom(left_fmt)
    except ValueError as exc:
        raise XmlDiffError('left', f'左侧 {exc}') from exc

    try:
        right_fmt, _rroot, right_map, _ = format_xml_with_tree(
            right_text,
            indent=indent,
            sort_attrs=ignore_attr_order,
            sort_children=ignore_child_order,
            preserve_leaf_whitespace=not ignore_whitespace,
            node_limit=1,
        )
        right_doc, _ = parse_xml_dom(right_fmt)
    except ValueError as exc:
        raise XmlDiffError('right', f'右侧 {exc}') from exc

    left_root = _root_element(left_doc)
    right_root = _root_element(right_doc)
    if left_root is None:
        raise XmlDiffError('left', '左侧 XML 缺少根元素')
    if right_root is None:
        raise XmlDiffError('right', '右侧 XML 缺少根元素')

    left_lines = left_fmt.splitlines()
    right_lines = right_fmt.splitlines()

    entries: list[XmlDiffEntry] = []
    left_line_status: dict[int, str] = {}
    right_line_status: dict[int, str] = {}
    left_inline_spans: dict[int, list[tuple[int, int]]] = {}
    right_inline_spans: dict[int, list[tuple[int, int]]] = {}

    def _span(pmap: dict[str, tuple[int, int]], xpath: str) -> tuple[int, int]:
        return pmap.get(xpath, (0, 0))

    def _add_entry(
        xpath: str,
        kind: str,
        lval: str,
        rval: str,
        ltype: str,
        rtype: str,
        *,
        left_xpath: str = '',
        right_xpath: str = '',
    ) -> None:
        lx = left_xpath or xpath
        rx = right_xpath or xpath
        ls, le = _span(left_map, lx)
        rs, re_ = _span(right_map, rx)
        anchor_l = ls if ls > 0 else _nearest_parent_line(left_map, lx)
        anchor_r = rs if rs > 0 else _nearest_parent_line(right_map, rx)
        entries.append(XmlDiffEntry(
            xpath=xpath,
            kind=kind,
            left_value=lval,
            right_value=rval,
            left_type=ltype,
            right_type=rtype,
            left_line=ls if ls > 0 else anchor_l,
            right_line=rs if rs > 0 else anchor_r,
            left_end_line=le if le > 0 else anchor_l,
            right_end_line=re_ if re_ > 0 else anchor_r,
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
                        left_inline_spans.setdefault(ls, []).extend(lsp)
                    if rsp:
                        right_inline_spans.setdefault(rs, []).extend(rsp)

    def _walk(lelem: minidom.Element, relem: minidom.Element, lpath: str, rpath: str) -> None:
        # 1. 比较属性
        lattrs = dict(_element_attrs(lelem, sort_attrs=ignore_attr_order))
        rattrs = dict(_element_attrs(relem, sort_attrs=ignore_attr_order))
        attr_keys = sorted(set(lattrs) | set(rattrs)) if ignore_attr_order else list(dict.fromkeys([*lattrs, *rattrs]))
        for key in attr_keys:
            ax_l = f'{lpath}/@{key}'
            ax_r = f'{rpath}/@{key}'
            if key in lattrs and key not in rattrs:
                _add_entry(ax_l, 'removed', lattrs[key], '', 'attr', '', left_xpath=ax_l, right_xpath=rpath)
            elif key in rattrs and key not in lattrs:
                _add_entry(ax_r, 'added', '', rattrs[key], '', 'attr', left_xpath=lpath, right_xpath=ax_r)
            else:
                lv = lattrs[key].strip() if ignore_whitespace else lattrs[key]
                rv = rattrs[key].strip() if ignore_whitespace else rattrs[key]
                if lv != rv:
                    _add_entry(ax_l, 'changed', lattrs[key], rattrs[key], 'attr', 'attr', left_xpath=ax_l, right_xpath=ax_r)

        # 2. 比较叶文本 vs 容器结构
        lkind, ltext = _leaf_text(lelem, ignore_whitespace=ignore_whitespace)
        rkind, rtext = _leaf_text(relem, ignore_whitespace=ignore_whitespace)

        if lkind != 'element' and rkind != 'element':
            if ltext != rtext:
                diff_kind = 'type_changed' if (lkind != rkind and 'empty' not in (lkind, rkind)) else 'changed'
                _add_entry(lpath, diff_kind, ltext, rtext, lkind, rkind, left_xpath=lpath, right_xpath=rpath)
            elif lkind != rkind and 'cdata' in (lkind, rkind):
                _add_entry(lpath, 'type_changed', ltext, rtext, lkind, rkind, left_xpath=lpath, right_xpath=rpath)
            return

        if lkind != 'element' or rkind != 'element':
            _add_entry(
                lpath,
                'type_changed',
                ltext if lkind != 'element' else _element_summary(lelem),
                rtext if rkind != 'element' else _element_summary(relem),
                lkind,
                rkind,
                left_xpath=lpath,
                right_xpath=rpath,
            )
            return

        # 3. 比较子元素（按标签名分组配对，避免缺少一个同级字段引起后续整段错位）
        lchildren = _child_elements(lelem, sort_children=ignore_child_order)
        rchildren = _child_elements(relem, sort_children=ignore_child_order)

        lgroups: dict[str, list[tuple[minidom.Element, str]]] = {}
        ltotals: dict[str, int] = {}
        for c in lchildren:
            ltotals[c.tagName] = ltotals.get(c.tagName, 0) + 1
        lseen: dict[str, int] = {}
        for c in lchildren:
            t = c.tagName
            lseen[t] = lseen.get(t, 0) + 1
            seg = f'{t}[{lseen[t]}]' if ltotals[t] > 1 else t
            lgroups.setdefault(t, []).append((c, f'{lpath}/{seg}'))

        rgroups: dict[str, list[tuple[minidom.Element, str]]] = {}
        rtotals: dict[str, int] = {}
        for c in rchildren:
            rtotals[c.tagName] = rtotals.get(c.tagName, 0) + 1
        rseen: dict[str, int] = {}
        for c in rchildren:
            t = c.tagName
            rseen[t] = rseen.get(t, 0) + 1
            seg = f'{t}[{rseen[t]}]' if rtotals[t] > 1 else t
            rgroups.setdefault(t, []).append((c, f'{rpath}/{seg}'))

        all_tags = sorted(set(lgroups) | set(rgroups)) if ignore_child_order else list(dict.fromkeys([*lgroups, *rgroups]))
        for tag in all_tags:
            l_list = lgroups.get(tag, [])
            r_list = rgroups.get(tag, [])
            max_len = max(len(l_list), len(r_list))
            for idx in range(max_len):
                if idx >= len(r_list):
                    ce, cx = l_list[idx]
                    ck, cv = _leaf_text(ce, ignore_whitespace=ignore_whitespace)
                    _add_entry(
                        cx,
                        'removed',
                        cv if ck != 'element' else _element_summary(ce),
                        '',
                        ck,
                        '',
                        left_xpath=cx,
                        right_xpath=rpath,
                    )
                elif idx >= len(l_list):
                    ce, cx = r_list[idx]
                    ck, cv = _leaf_text(ce, ignore_whitespace=ignore_whitespace)
                    _add_entry(
                        cx,
                        'added',
                        '',
                        cv if ck != 'element' else _element_summary(ce),
                        '',
                        ck,
                        left_xpath=lpath,
                        right_xpath=cx,
                    )
                else:
                    le_c, lx_c = l_list[idx]
                    re_c, rx_c = r_list[idx]
                    _walk(le_c, re_c, lx_c, rx_c)

    if left_root.tagName != right_root.tagName:
        _add_entry(
            f'/{left_root.tagName} ↔ /{right_root.tagName}',
            'type_changed',
            f'<{left_root.tagName}>',
            f'<{right_root.tagName}>',
            'element',
            'element',
            left_xpath=f'/{left_root.tagName}',
            right_xpath=f'/{right_root.tagName}',
        )
    else:
        root_xp = f'/{left_root.tagName}'
        _walk(left_root, right_root, root_xp, root_xp)

    return XmlDiffResult(
        left_formatted=left_fmt,
        right_formatted=right_fmt,
        entries=entries,
        left_line_status=left_line_status,
        right_line_status=right_line_status,
        left_inline_spans=left_inline_spans,
        right_inline_spans=right_inline_spans,
    )


def format_xml_diff_report(result: XmlDiffResult, *, language: str = 'zh') -> str:
    """生成可直接粘贴到缺陷单/群聊的 XML 差异摘要。"""
    zh = language == 'zh'
    counts = result.counts()
    if result.is_equal:
        return 'XML 对比结果：完全一致（0 处差异）' if zh else 'XML Diff: Identical (0 differences)'
    header = (
        f"XML 对比共发现 {counts['total']} 处差异"
        f"（修改 {counts['changed']} · 类型/结构不同 {counts['type_changed']} · 仅右侧新增 {counts['added']} · 仅左侧删除 {counts['removed']}）"
        if zh else
        f"XML Diff found {counts['total']} difference(s) "
        f"(changed {counts['changed']}, type/struct {counts['type_changed']}, added {counts['added']}, removed {counts['removed']})"
    )
    kind_labels = {
        'changed': '值不一致' if zh else 'CHANGED',
        'type_changed': '类型/结构不同' if zh else 'TYPE',
        'added': '仅右侧新增' if zh else 'ADDED',
        'removed': '仅左侧删除' if zh else 'REMOVED',
    }
    lines = [header, '']
    for idx, entry in enumerate(result.entries, 1):
        tag = kind_labels.get(entry.kind, entry.kind)
        if entry.kind == 'added':
            detail = f'+ {entry.right_value[:160]}'
        elif entry.kind == 'removed':
            detail = f'- {entry.left_value[:160]}'
        else:
            detail = f'{entry.left_value[:100]} ({entry.left_type}) → {entry.right_value[:100]} ({entry.right_type})'
        lines.append(f'{idx}. [{tag}] {entry.xpath} (L{entry.left_line} ↔ R{entry.right_line}): {detail}')
    return '\n'.join(lines)
