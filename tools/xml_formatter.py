# -*- coding: utf-8 -*-
"""XML 美化与结构树纯逻辑：去外层引号、反转义、保留声明、单行叶节点与精确行号树。与 Qt 解耦便于单测。"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
from xml.dom import Node, minidom
from xml.parsers import expat
from xml.parsers.expat import ExpatError

_XML_DECL_RE = re.compile(r'^\s*(<\?xml\b[^?]*\?>)', re.IGNORECASE | re.DOTALL)
_ESCAPE_HINT_RE = re.compile(r'\\[nrt"\\/]|\\u[0-9a-fA-F]{4}')
# 声明中的 encoding="..." / encoding='...'
_XML_ENCODING_ATTR_RE = re.compile(
    r'(<\?xml\b[^?]*?\bencoding\s*=\s*)([\'"])([^\'"]+)\2',
    re.IGNORECASE | re.DOTALL,
)
# Expat/minidom 仅可靠支持的“单字节/UTF”族；其余声明会导致 multi-byte encodings are not supported
_EXPAT_SAFE_ENCODINGS = frozenset({
    'utf-8', 'utf8', 'utf-16', 'utf16', 'utf-16le', 'utf-16be',
    'ascii', 'us-ascii', 'iso-8859-1', 'latin-1', 'latin1',
    'iso8859-1', 'iso_8859_1',
})
_NUMBER_RE = re.compile(r'^-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?$')


@dataclass(frozen=True)
class XmlTreeNode:
    """XML 树形节点（供字段名/类型/值树、子节点表、XPath 联动及 XML 对比复用）。"""

    xpath: str
    tag: str          # 元素标签名或 @属性名
    node_kind: str    # 'element' | 'attr' | 'string' | 'number' | 'boolean' | 'cdata' | 'empty'
    value: str        # 叶子文本/属性值，或容器摘要文本
    raw_xml: str      # 本节点的序列化 XML（属性节点为 name="value"）
    start_line: int   # 1-based 起始行
    end_line: int     # 1-based 结束行（含）
    children: tuple['XmlTreeNode', ...] = ()
    elem_count: int = 0
    attr_count: int = 0

    @property
    def display_name(self) -> str:
        """树形字段名：同名重复兄弟显示 Tag[1]/Tag[2]，属性显示 @name，唯一标签显示 Tag。"""
        if self.node_kind == 'attr':
            return self.tag
        seg = self.xpath.rsplit('/', 1)[-1] if self.xpath else self.tag
        return seg or self.tag


def infer_xml_scalar_kind(text: str) -> str:
    """推断 XML 叶子文本的展示类型（参考 JSON 类型着色：number / boolean / string / empty）。"""
    stripped = (text or '').strip()
    if not stripped:
        return 'empty'
    if stripped.lower() in ('true', 'false'):
        return 'boolean'
    if _NUMBER_RE.fullmatch(stripped):
        return 'number'
    return 'string'


def _strip_outer_double_quotes(text: str) -> str:
    """去掉首尾成对的英文双引号（可多层），中间内容保留。"""
    s = text
    while len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        s = s[1:-1].strip()
    return s


def _try_json_string_unescape(text: str) -> str | None:
    """把 JSON/日志里的转义字符串反解成真实文本。失败返回 None。"""
    candidates = [text]
    if not (text.startswith('"') and text.endswith('"')):
        candidates.append('"' + text + '"')
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
        if isinstance(value, str) and value:
            return value
    return None


def _looks_like_escaped(text: str) -> bool:
    return bool(_ESCAPE_HINT_RE.search(text))


def normalize_xml_input(text: str) -> str:
    """清洗粘贴文本：去空白、外层引号，并尽量反转义成真实 XML 源。"""
    if text is None or not str(text).strip():
        raise ValueError('XML 内容为空')
    s = str(text).strip()
    s = _strip_outer_double_quotes(s)
    if not s:
        raise ValueError('XML 内容为空')

    if _looks_like_escaped(s) or ('\\' in s and '<' in s):
        unescaped = _try_json_string_unescape(s)
        if unescaped is not None:
            s = unescaped.strip()
            s = _strip_outer_double_quotes(s)

    if not s:
        raise ValueError('XML 内容为空')
    return s


def _extract_declaration(raw: str) -> str | None:
    match = _XML_DECL_RE.match(raw)
    return match.group(1).strip() if match else None


def _declared_encoding(raw: str) -> str | None:
    match = _XML_ENCODING_ATTR_RE.search(raw or '')
    if not match:
        return None
    return (match.group(3) or '').strip() or None


def _is_expat_safe_encoding(name: str | None) -> bool:
    if not name:
        return True
    key = name.strip().lower().replace('_', '-')
    if key in _EXPAT_SAFE_ENCODINGS:
        return True
    if key.replace('-', '') in ('utf8', 'utf16', 'usascii', 'latin1', 'iso88591'):
        return True
    return False


def _prepare_xml_for_expat(raw: str) -> str:
    """把声明 encoding 改写为 UTF-8，避免 Expat「multi-byte encodings are not supported」。"""
    if not raw:
        return raw
    enc = _declared_encoding(raw)
    if _is_expat_safe_encoding(enc):
        return raw

    def _repl(match: re.Match) -> str:
        return f'{match.group(1)}{match.group(2)}utf-8{match.group(2)}'

    rewritten, count = _XML_ENCODING_ATTR_RE.subn(_repl, raw, count=1)
    return rewritten if count else raw


def _format_parse_error(exc: ExpatError) -> str:
    line = getattr(exc, 'lineno', None) or 1
    col = (getattr(exc, 'offset', None) or 0) + 1
    message = exc.args[0] if exc.args else str(exc)
    low = str(message).lower()
    if 'multi-byte' in low or 'encoding' in low:
        return (
            f'XML 格式错误：第 {line} 行，第 {col} 列，{message}。'
            '若声明为 GBK/GB2312 等，请升级本工具后重试（已自动按 UTF-8 解析并保留原声明）。'
        )
    return f'XML 格式错误：第 {line} 行，第 {col} 列，{message}'


def parse_xml_dom(text: str) -> tuple[minidom.Document, str | None]:
    """规范化并解析 XML 为 DOM 文档与原始 XML 声明。"""
    raw = normalize_xml_input(text)
    original_decl = _extract_declaration(raw)
    parse_source = _prepare_xml_for_expat(raw)
    try:
        document = minidom.parseString(parse_source.encode('utf-8'))
    except ExpatError as exc:
        raise ValueError(_format_parse_error(exc)) from exc
    except Exception as exc:  # noqa: BLE001 — 统一为可展示错误
        msg = str(exc)
        if 'multi-byte' in msg.lower():
            raise ValueError(
                'XML 解析失败：声明编码不被解析器支持。'
                '内容已是文本时，请将 encoding 改为 UTF-8 后重试，或升级后的版本会自动处理。'
            ) from exc
        raise ValueError(f'XML 解析失败：{exc}') from exc
    return document, original_decl


def _escape_text(value: str) -> str:
    return (
        value.replace('&', '&amp;')
        .replace('<', '&lt;')
        .replace('>', '&gt;')
    )


def _escape_attr(value: str) -> str:
    return (
        value.replace('&', '&amp;')
        .replace('<', '&lt;')
        .replace('>', '&gt;')
        .replace('"', '&quot;')
    )


def _element_attrs(element: minidom.Element, *, sort_attrs: bool = False) -> list[tuple[str, str]]:
    attrs = element.attributes
    if not attrs or not attrs.length:
        return []
    pairs = [(str(attrs.item(i).name), str(attrs.item(i).value or '')) for i in range(attrs.length)]
    if sort_attrs:
        pairs.sort(key=lambda pair: pair[0])
    return pairs


def _format_attributes(element: minidom.Element, *, sort_attrs: bool = False) -> str:
    pairs = _element_attrs(element, sort_attrs=sort_attrs)
    if not pairs:
        return ''
    return ' ' + ' '.join(f'{k}="{_escape_attr(v)}"' for k, v in pairs)


def _significant_children(node: Node) -> list[Node]:
    """过滤元素之间的纯空白缩进节点，保留有意义文本、CDATA、注释与子元素。"""
    result: list[Node] = []
    for child in list(node.childNodes):
        if child.nodeType == Node.TEXT_NODE and not (child.data or '').strip():
            continue
        result.append(child)
    return result


def _serialize_inline(node: Node, *, sort_attrs: bool = False) -> str:
    """紧凑行内序列化（用于混合内容节点、压缩单行与规范化排序键）。"""
    ntype = node.nodeType
    if ntype == Node.TEXT_NODE:
        return _escape_text(node.data or '')
    if ntype == Node.CDATA_SECTION_NODE:
        return f'<![CDATA[{node.data}]]>'
    if ntype == Node.COMMENT_NODE:
        return f'<!--{node.data}-->'
    if ntype == Node.PROCESSING_INSTRUCTION_NODE:
        data = (node.data or '').strip()
        return f'<?{node.target} {data}?>' if data else f'<?{node.target}?>'
    if ntype == Node.ELEMENT_NODE:
        tag = node.tagName
        attr_str = _format_attributes(node, sort_attrs=sort_attrs)
        children = _significant_children(node)
        if not children:
            return f'<{tag}{attr_str}/>'
        inner = ''.join(_serialize_inline(c, sort_attrs=sort_attrs) for c in children)
        return f'<{tag}{attr_str}>{inner}</{tag}>'
    return ''


def _child_sort_key(node: Node) -> tuple[int, str, str]:
    if node.nodeType == Node.ELEMENT_NODE:
        return (0, node.tagName, _serialize_inline(node, sort_attrs=True))
    return (1, '', _serialize_inline(node, sort_attrs=True))


def _serialize_pretty_and_tree(
    node: Node,
    level: int,
    indent: str,
    out: list[str],
    *,
    parent_xpath: str = '',
    xpath_segment: str = '',
    sort_attrs: bool = False,
    sort_children: bool = False,
    preserve_leaf_whitespace: bool = False,
    xpath_lines: dict[str, tuple[int, int]] | None = None,
    node_budget: list[int] | None = None,
) -> XmlTreeNode | None:
    """同步美化输出文本并构建带精确 1-based 行号的 XmlTreeNode。"""
    prefix = indent * level
    ntype = node.nodeType

    if ntype == Node.COMMENT_NODE:
        comment = (node.data or '').strip('\r\n')
        if '\n' in comment:
            lines = [ln.strip() for ln in comment.splitlines()]
            out.append(f'{prefix}<!--')
            for ln in lines:
                out.append(f'{prefix}{indent}{ln}' if ln else '')
            out.append(f'{prefix}-->')
        else:
            out.append(f'{prefix}<!-- {comment.strip()} -->' if comment.strip() else f'{prefix}<!---->')
        return None

    if ntype == Node.PROCESSING_INSTRUCTION_NODE:
        data = (node.data or '').strip()
        out.append(f'{prefix}<?{node.target} {data}?>' if data else f'{prefix}<?{node.target}?>')
        return None

    if ntype == Node.CDATA_SECTION_NODE:
        out.append(f'{prefix}<![CDATA[{node.data}]]>')
        return None

    if ntype == Node.DOCUMENT_TYPE_NODE:
        out.append(node.toxml().strip())
        return None

    if ntype == Node.TEXT_NODE:
        text = (node.data or '').strip()
        if text:
            out.append(f'{prefix}{_escape_text(text)}')
        return None

    if ntype != Node.ELEMENT_NODE:
        return None

    tag = node.tagName
    seg = xpath_segment or tag
    xpath = f'{parent_xpath}/{seg}' if parent_xpath else f'/{seg}'
    attr_pairs = _element_attrs(node, sort_attrs=sort_attrs)
    attr_str = (' ' + ' '.join(f'{k}="{_escape_attr(v)}"' for k, v in attr_pairs)) if attr_pairs else ''
    children = _significant_children(node)
    start_line = len(out) + 1

    # 预先构建属性子节点（行号锚定在开标签所在行）
    attr_nodes: list[XmlTreeNode] = []
    for k, v in attr_pairs:
        ax = f'{xpath}/@{k}'
        if xpath_lines is not None:
            xpath_lines[ax] = (start_line, start_line)
        if node_budget is None or node_budget[0] > 0:
            if node_budget is not None:
                node_budget[0] -= 1
            attr_nodes.append(XmlTreeNode(
                xpath=ax,
                tag=f'@{k}',
                node_kind='attr',
                value=v,
                raw_xml=f'{k}="{_escape_attr(v)}"',
                start_line=start_line,
                end_line=start_line,
                children=(),
            ))

    # 1. 空元素：干净自闭合 <Tag .../>
    if not children:
        out.append(f'{prefix}<{tag}{attr_str}/>')
        end_line = len(out)
        if xpath_lines is not None:
            xpath_lines[xpath] = (start_line, end_line)
        if node_budget is not None and node_budget[0] <= 0:
            return None
        if node_budget is not None:
            node_budget[0] -= 1
        summary = f'{{{len(attr_nodes)} 属性}}' if attr_nodes else ''
        return XmlTreeNode(
            xpath=xpath,
            tag=tag,
            node_kind='element' if attr_nodes else 'empty',
            value=summary,
            raw_xml=out[-1].strip(),
            start_line=start_line,
            end_line=end_line,
            children=tuple(attr_nodes),
            elem_count=0,
            attr_count=len(attr_nodes),
        )

    # 2. 纯文本叶节点：单行 <Tag>内容</Tag>（多行文本保留原换行）
    if all(c.nodeType == Node.TEXT_NODE for c in children):
        raw_text = ''.join(c.data or '' for c in children)
        display_text = raw_text if preserve_leaf_whitespace else raw_text.strip()
        if '\n' not in display_text:
            out.append(f'{prefix}<{tag}{attr_str}>{_escape_text(display_text)}</{tag}>')
        else:
            out.append(f'{prefix}<{tag}{attr_str}>')
            for ln in raw_text.strip('\r\n').splitlines():
                line_val = ln if preserve_leaf_whitespace else ln.strip()
                out.append(f'{prefix}{indent}{_escape_text(line_val)}' if line_val else '')
            out.append(f'{prefix}</{tag}>')
        end_line = len(out)
        if xpath_lines is not None:
            xpath_lines[xpath] = (start_line, end_line)
        if node_budget is not None and node_budget[0] <= 0:
            return None
        if node_budget is not None:
            node_budget[0] -= 1
        snippet = '\n'.join(ln[len(prefix):] if ln.startswith(prefix) else ln for ln in out[start_line - 1:end_line])
        return XmlTreeNode(
            xpath=xpath,
            tag=tag,
            node_kind=infer_xml_scalar_kind(display_text),
            value=display_text,
            raw_xml=snippet,
            start_line=start_line,
            end_line=end_line,
            children=tuple(attr_nodes),
            elem_count=0,
            attr_count=len(attr_nodes),
        )

    # 3. 单一 CDATA 子节点
    if len(children) == 1 and children[0].nodeType == Node.CDATA_SECTION_NODE:
        cdata = children[0].data or ''
        if '\n' not in cdata:
            out.append(f'{prefix}<{tag}{attr_str}><![CDATA[{cdata}]]></{tag}>')
        else:
            out.append(f'{prefix}<{tag}{attr_str}>')
            out.append(f'{prefix}{indent}<![CDATA[{cdata}]]>')
            out.append(f'{prefix}</{tag}>')
        end_line = len(out)
        if xpath_lines is not None:
            xpath_lines[xpath] = (start_line, end_line)
        if node_budget is not None and node_budget[0] <= 0:
            return None
        if node_budget is not None:
            node_budget[0] -= 1
        snippet = '\n'.join(ln[len(prefix):] if ln.startswith(prefix) else ln for ln in out[start_line - 1:end_line])
        return XmlTreeNode(
            xpath=xpath,
            tag=tag,
            node_kind='cdata',
            value=cdata,
            raw_xml=snippet,
            start_line=start_line,
            end_line=end_line,
            children=tuple(attr_nodes),
            elem_count=0,
            attr_count=len(attr_nodes),
        )

    # 4. 混合文本 + 子元素（如富文本 <p>Hello <b>world</b></p>）
    has_text = any(c.nodeType == Node.TEXT_NODE and (c.data or '').strip() for c in children)
    has_elem = any(c.nodeType == Node.ELEMENT_NODE for c in children)
    if has_text and has_elem:
        inline = ''.join(_serialize_inline(c, sort_attrs=sort_attrs) for c in node.childNodes).strip()
        if '\n' not in inline and len(inline) <= 180:
            out.append(f'{prefix}<{tag}{attr_str}>{inline}</{tag}>')
            end_line = len(out)
            if xpath_lines is not None:
                xpath_lines[xpath] = (start_line, end_line)
            if node_budget is not None and node_budget[0] <= 0:
                return None
            if node_budget is not None:
                node_budget[0] -= 1
            return XmlTreeNode(
                xpath=xpath,
                tag=tag,
                node_kind='string',
                value=inline,
                raw_xml=out[-1].strip(),
                start_line=start_line,
                end_line=end_line,
                children=tuple(attr_nodes),
                elem_count=0,
                attr_count=len(attr_nodes),
            )

    # 5. 容器元素：逐级清晰缩进，同级同名标签按 XPath 序号 [1], [2]... 区分
    ordered_children = sorted(children, key=_child_sort_key) if sort_children else children
    tag_totals: dict[str, int] = {}
    for c in ordered_children:
        if c.nodeType == Node.ELEMENT_NODE:
            tag_totals[c.tagName] = tag_totals.get(c.tagName, 0) + 1
    tag_seen: dict[str, int] = {}

    out.append(f'{prefix}<{tag}{attr_str}>')
    child_nodes: list[XmlTreeNode] = list(attr_nodes)
    elem_count = 0
    for child in ordered_children:
        child_seg = ''
        if child.nodeType == Node.ELEMENT_NODE:
            elem_count += 1
            ctag = child.tagName
            tag_seen[ctag] = tag_seen.get(ctag, 0) + 1
            child_seg = f'{ctag}[{tag_seen[ctag]}]' if tag_totals.get(ctag, 0) > 1 else ctag
        cnode = _serialize_pretty_and_tree(
            child,
            level + 1,
            indent,
            out,
            parent_xpath=xpath,
            xpath_segment=child_seg,
            sort_attrs=sort_attrs,
            sort_children=sort_children,
            preserve_leaf_whitespace=preserve_leaf_whitespace,
            xpath_lines=xpath_lines,
            node_budget=node_budget,
        )
        if cnode is not None:
            child_nodes.append(cnode)
    out.append(f'{prefix}</{tag}>')
    end_line = len(out)
    if xpath_lines is not None:
        xpath_lines[xpath] = (start_line, end_line)
    if node_budget is not None and node_budget[0] <= 0:
        return None
    if node_budget is not None:
        node_budget[0] -= 1
    parts = []
    if elem_count:
        parts.append(f'{elem_count} 子节点')
    if attr_nodes:
        parts.append(f'{len(attr_nodes)} 属性')
    summary = '{' + ' · '.join(parts) + '}' if parts else '{0}'
    snippet = '\n'.join(ln[len(prefix):] if ln.startswith(prefix) else ln for ln in out[start_line - 1:end_line])
    return XmlTreeNode(
        xpath=xpath,
        tag=tag,
        node_kind='element',
        value=summary,
        raw_xml=snippet,
        start_line=start_line,
        end_line=end_line,
        children=tuple(child_nodes),
        elem_count=elem_count,
        attr_count=len(attr_nodes),
    )


def map_raw_xml_element_lines(raw_text: str) -> list[tuple[str, int, int]]:
    """按文档前序收集原始 XML 文本中每个元素的 (tag, start_line, end_line)，失败返回空列表。"""
    if not raw_text or not raw_text.strip():
        return []
    parse_source = _prepare_xml_for_expat(raw_text)
    parser = expat.ParserCreate()
    records: list[list] = []
    stack: list[int] = []

    def _on_start(name, _attrs):
        idx = len(records)
        line = int(parser.CurrentLineNumber or 1)
        records.append([str(name), line, line])
        stack.append(idx)

    def _on_end(_name):
        if stack:
            idx = stack.pop()
            records[idx][2] = int(parser.CurrentLineNumber or records[idx][1])

    parser.StartElementHandler = _on_start
    parser.EndElementHandler = _on_end
    try:
        parser.Parse(parse_source.encode('utf-8'), True)
    except Exception:
        return []
    return [(r[0], r[1], r[2]) for r in records]


def format_xml_with_tree(
    text: str,
    *,
    indent: str = '  ',
    sort_attrs: bool = False,
    sort_children: bool = False,
    preserve_leaf_whitespace: bool = False,
    node_limit: int = 20_000,
) -> tuple[str, XmlTreeNode | None, dict[str, tuple[int, int]], bool]:
    """美化 XML 并同步返回 (formatted_text, root_node, xpath_line_map, truncated)。"""
    document, original_decl = parse_xml_dom(text)
    lines: list[str] = []
    xpath_lines: dict[str, tuple[int, int]] = {}
    budget = [max(1, int(node_limit))]
    if original_decl:
        lines.append(original_decl)
    root_node: XmlTreeNode | None = None
    for child in document.childNodes:
        node = _serialize_pretty_and_tree(
            child,
            0,
            indent,
            lines,
            sort_attrs=sort_attrs,
            sort_children=sort_children,
            preserve_leaf_whitespace=preserve_leaf_whitespace,
            xpath_lines=xpath_lines,
            node_budget=budget,
        )
        if node is not None and root_node is None:
            root_node = node
    if not lines:
        raise ValueError('XML 内容为空')
    return '\n'.join(lines) + '\n', root_node, xpath_lines, budget[0] <= 0


def format_xml_text(text: str, indent: str = '  ') -> str:
    """规范化输入并美化 XML（叶节点单行、空节点自闭合、保留原声明）。"""
    formatted, _root, _map, _trunc = format_xml_with_tree(text, indent=indent, node_limit=1)
    return formatted


def minify_xml_text(text: str) -> str:
    """将 XML 压缩为紧凑单行（保留原声明、有意义文本与 CDATA）。"""
    document, original_decl = parse_xml_dom(text)
    parts: list[str] = []
    if original_decl:
        parts.append(original_decl)
    for child in document.childNodes:
        if child.nodeType == Node.TEXT_NODE and not (child.data or '').strip():
            continue
        if child.nodeType == Node.DOCUMENT_TYPE_NODE:
            parts.append(child.toxml().strip())
        else:
            rendered = _serialize_inline(child)
            if rendered:
                parts.append(rendered)
    result = ''.join(parts).strip()
    if not result:
        raise ValueError('XML 内容为空')
    return result
