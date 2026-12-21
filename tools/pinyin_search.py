# -*- coding: utf-8 -*-
"""统一拼音/首字母搜索（完全离线可用）。

- 原文、全拼、首字母、中英数混合
- 优先本机已打包的 pypinyin（不访问网络）
- 无 pypinyin 时：用 GBK 编码区间推算首字母（离线、无外网、无额外下载）
- 索引仅含非敏感元数据，禁止写入报文/密钥/Cookie
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from typing import Iterable

_PYPINYIN = False
Style = None  # type: ignore
lazy_pinyin = None  # type: ignore
try:
    # 仅本地 import；打包进 Private 后离线可用，绝不联网
    from pypinyin import Style as _Style, lazy_pinyin as _lazy_pinyin

    Style = _Style
    lazy_pinyin = _lazy_pinyin
    _PYPINYIN = True
except Exception:
    _PYPINYIN = False


# 手工补充表（业务高频 + 多音字偏好）
_INITIAL_MAP = {
    '车': 'c', '重': 'z', '长': 'c', '行': 'x', '区': 'q', '会': 'h', '还': 'h',
    '着': 'z', '得': 'd', '地': 'd', '的': 'd', '了': 'l', '吗': 'm', '呢': 'n',
    '啊': 'a', '哦': 'o', '嗯': 'e', '么': 'm', '哪': 'n', '那': 'n',
}

# GBK 双字节汉字 → 拼音首字母区间（离线算法，覆盖常用汉字）
# 数据为公知编码区间，无网络、无第三方服务
_GBK_INITIAL_RANGES = (
    (0xB0A1, 0xB0C4, 'a'), (0xB0C5, 0xB2C0, 'b'), (0xB2C1, 0xB4ED, 'c'),
    (0xB4EE, 0xB6E9, 'd'), (0xB6EA, 0xB7A1, 'e'), (0xB7A2, 0xB8C0, 'f'),
    (0xB8C1, 0xB9FD, 'g'), (0xB9FE, 0xBBF6, 'h'), (0xBBF7, 0xBFA5, 'j'),
    (0xBFA6, 0xC0AB, 'k'), (0xC0AC, 0xC2E7, 'l'), (0xC2E8, 0xC4C2, 'm'),
    (0xC4C3, 0xC5B5, 'n'), (0xC5B6, 0xC5BD, 'o'), (0xC5BE, 0xC6D9, 'p'),
    (0xC6DA, 0xC8BA, 'q'), (0xC8BB, 0xC8F5, 'r'), (0xC8F6, 0xCBF9, 's'),
    (0xCBFA, 0xCDD9, 't'), (0xCDDA, 0xCEF3, 'w'), (0xCEF4, 0xD1B8, 'x'),
    (0xD1B9, 0xD4D0, 'y'), (0xD4D1, 0xD7F9, 'z'),
)

_VOWEL_STRIP = re.compile(r'[^a-z0-9]+')
_SYLLABLE_SPLIT = re.compile(r'[^a-z0-9]+')
_SPACE_RE = re.compile(r'[\s_\-·./\\:]+')
# IP、版本号、带端口的地址保持一整段。拆开后 25 会命中 1125，200 会命中 20000。
_DOTTED_NUMBER = re.compile(r'\d+(?:\.\d+)+(?::\d+)?')
# 带连字符/下划线的编号、日期、标识符（如 REQ-20261014-0007-SP、BUG-017、2027-01-07、order_no_1）
_COMPOUND_CODE = re.compile(r'[a-z0-9]+(?:[-_][a-z0-9]+)+')
# 统一保护结构化 ASCII 词：URL、盘符/前导路径与后缀（.sql / /api/v1 / D:\a\b）、
# 命令行参数开关（-ef / --no-pager）、复合编号/文件名/版本号/域名/IP:端口/时间
# （REQ-20261014-0007-SP、ecif-admin_system.log、v1.2.3、08:30:00）。
_STRUCTURED_TOKEN = re.compile(
    r'(?:[a-z][a-z0-9+.-]*://(?:[a-z0-9._~:/?#@!$&\'*+,;=%-]*[a-z0-9/_~#&=%-]|[a-z0-9]))'
    r'|(?:[a-z]:[\\/][a-z0-9]+(?:[-_./\\:][a-z0-9]+)*)'
    r'|(?:(?<![a-z0-9])(?:--?|[./\\])[a-z0-9]+(?:[-_./\\:][a-z0-9]+)*)'
    r'|(?:[a-z0-9]+(?:[-_./\\:][a-z0-9]+)+)'
)


def _protect_structured_tokens(text: str) -> tuple[str, list[str]]:
    held: list[str] = []

    def _hold(match: re.Match) -> str:
        held.append(match.group(0))
        return f'\x00{len(held) - 1}\x00'

    return _STRUCTURED_TOKEN.sub(_hold, text), held


def normalize_query(text: str) -> str:
    s = unicodedata.normalize('NFKD', str(text or '')).replace('\x00', ' ')
    s = ''.join(ch for ch in s if not unicodedata.combining(ch))
    s = s.casefold().strip()
    s, held = _protect_structured_tokens(s)
    s = _SPACE_RE.sub(' ', s)
    # 必须再 strip：否则 "..." 会变成 " "（真值非空），导致当作「有查询」却 0 个 token → 误显示全部
    s = s.strip()
    for index, token in enumerate(held):
        s = s.replace(f'\x00{index}\x00', token)
    return ' '.join(s.split())


def _gbk_initial(ch: str) -> str:
    """离线：GBK 区间推算首字母。"""
    if ch in _INITIAL_MAP:
        return _INITIAL_MAP[ch]
    try:
        raw = ch.encode('gbk')
    except Exception:
        return ''
    if len(raw) != 2:
        return ''
    code = (raw[0] << 8) | raw[1]
    for start, end, letter in _GBK_INITIAL_RANGES:
        if start <= code <= end:
            return letter
    return ''


def _char_initial(ch: str) -> str:
    if not ch:
        return ''
    if ch.isascii() and ch.isalnum():
        return ch.lower()
    if '\u4e00' <= ch <= '\u9fff':
        return _gbk_initial(ch) or _INITIAL_MAP.get(ch, '')
    return _INITIAL_MAP.get(ch, '')


@lru_cache(maxsize=16384)
def pinyin_full(text: str) -> str:
    """全拼。有本地 pypinyin 用库；否则离线场景退化为「首字母串 + 原文 ascii」。"""
    s = str(text or '')
    if not s:
        return ''
    if _PYPINYIN and lazy_pinyin is not None:
        try:
            parts = lazy_pinyin(s, style=Style.NORMAL, errors='default')
            return ' '.join(str(p) for p in parts if p).casefold()
        except Exception:
            pass
    # 离线无全拼字典：用首字母空格分隔作为弱全拼，保证至少能搜字母
    initials = []
    ascii_buf = []
    for ch in s:
        if ch.isascii() and ch.isalnum():
            ascii_buf.append(ch.lower())
        else:
            if ascii_buf:
                initials.append(''.join(ascii_buf))
                ascii_buf = []
            ini = _char_initial(ch)
            if ini:
                initials.append(ini)
    if ascii_buf:
        initials.append(''.join(ascii_buf))
    return ' '.join(initials)


@lru_cache(maxsize=16384)
def pinyin_initials(text: str) -> str:
    """拼音首字母连续串，如 车险承保 → cxcb（离线 GBK 可算）。"""
    s = str(text or '')
    if not s:
        return ''
    if _PYPINYIN and lazy_pinyin is not None:
        try:
            parts = lazy_pinyin(s, style=Style.FIRST_LETTER, errors='default')
            return ''.join(str(p)[:1] for p in parts if p).casefold()
        except Exception:
            pass
    return ''.join(_char_initial(ch) for ch in s)


def build_search_blob(*parts: object) -> str:
    raw_bits = []
    full_bits = []
    init_bits = []
    for part in parts:
        if part is None:
            continue
        text = str(part).strip()
        if not text:
            continue
        raw_bits.append(text)
        full_bits.append(pinyin_full(text))
        init_bits.append(pinyin_initials(text))
    raw = '\n'.join(raw_bits)
    full = ' '.join(x for x in full_bits if x)
    # 不同字段首字母之间保留空格，避免跨字段首尾字母意外拼出假命中（如字段A末字z + 字段B首字z → zz）
    initials = ' '.join(x for x in init_bits if x)
    compact_full = _VOWEL_STRIP.sub('', full)
    # 首行必须是「可见原文」专用（供单字母/中文原文匹配），不要把拼音拼进首行。
    # 旧实现 normalize_query(整段) 会把换行压成空格，导致 e 命中 che、乱输仍像有结果。
    raw_line = normalize_query(raw)
    return '\n'.join([
        raw_line,
        full,
        compact_full,
        initials,
        initials,
    ])


def _has_cjk(text: str) -> bool:
    return any('\u4e00' <= c <= '\u9fff' for c in (text or ''))


def _latin_token(text: str) -> str:
    """仅保留 a-z0-9，用于拼音/英文紧凑匹配。绝不把中文压成空串后当命中。"""
    return _VOWEL_STRIP.sub('', (text or '').casefold())


def _matches_syllable_sequence(spaced_full: str, latin: str, *, allow_prefix: bool = True) -> bool:
    """按音节边界匹配连续全拼，防止 'in' 撞进 'jin' 或 'ip' 跨字拼出 'x[i][p]i'。

    当 allow_prefix=False（如长正文搜 3–4 字母英文缩写 sit/dev/log）时，要求完整命中一个或多个整音节，
    杜绝 'sit' 撞进 '四条(si tiao)' 这类半音节假命中。
    """
    if not spaced_full or not latin:
        return False
    tokens = [tok for tok in _SYLLABLE_SPLIT.split(spaced_full.casefold()) if tok]
    if not tokens:
        return False
    first_ch = latin[0]
    target_len = len(latin)
    total = len(tokens)
    for start in range(total):
        tok0 = tokens[start]
        if not tok0.startswith(first_ch):
            continue
        if tok0 == latin or (allow_prefix and tok0.startswith(latin)):
            return True
        if not latin.startswith(tok0):
            continue
        acc = tok0
        idx = start + 1
        while idx < total and len(acc) < target_len:
            acc += tokens[idx]
            idx += 1
        if acc == latin or (allow_prefix and acc.startswith(latin)):
            return True
    return False


def match_query(blob_or_text: str, query: str, *, allow_initials: bool = True) -> bool:
    """多词 AND；支持原文、音节边界全拼、首字母。完全离线。

    重要约束（防「乱输也显示全部」与英文缩写乱撞拼音）：
    - 空查询 → True（展示全部）
    - 纯标点/无有效 token → False（无命中）
    - 禁止用空串 ``'' in blob``（Python 恒 True）判定命中
    - 单字母只匹配「可见原文」，不在拼音索引里找（避免 e 命中 che）
    - 全拼必须从音节起始位置对齐匹配（杜绝 in 命中 jin、ip 跨字命中 xipi）
    - ``allow_initials=False`` 时关闭首字母匹配并要求全拼长度 ≥ 3（适合长正文与大表格行，避免 2 字母缩写乱撞）
    """
    raw_query = str(query or '')
    q = normalize_query(query)
    if not q:
        # 仅空白 → 展示全部；纯标点（归一化后变空）→ 无命中
        return not bool(raw_query.strip())

    terms = [t for t in q.split() if t]
    if not terms:
        return not bool(raw_query.strip())

    src = blob_or_text or ''
    # 已是 build_search_blob 产物：首行=原文，后续=拼音索引
    looks_like_blob = ('\n' in src) and (src.count('\n') >= 2)
    if looks_like_blob:
        blob = src
        raw_visible = normalize_query(src.split('\n', 1)[0])
    else:
        blob = build_search_blob(src)
        raw_visible = normalize_query(src)

    # blob 行：0 原文 / 1 空格分隔全拼 / 2 紧凑全拼（仅保留兼容，不再做无边界子串匹配）/ 3 首字母串
    lines = blob.split('\n')
    raw_line = lines[0] if lines else raw_visible
    spaced_full = lines[1] if len(lines) > 1 else ''
    init_line = (lines[3] if len(lines) > 3 else '').casefold()
    meaningful = 0

    for term in terms:
        matched = False
        latin = _latin_token(term)
        has_cjk = _has_cjk(term)

        if not has_cjk and not latin:
            # 纯标点 token：忽略
            continue

        if term.isascii() and term.isalpha():
            # 仅纯 ASCII 字母词允许先精确原文、再走音节边界全拼/首字母匹配；
            # 含数字、标点符号（如 c++ / a@b）或结构化编号/路径/文件名/IP 绝不剥标点也不进拼音索引。
            if term in raw_visible or term in raw_line:
                matched = True
            elif len(term) >= 2:
                # 音节边界全拼：关闭首字母模式（正文/表格行）时要求 ≥3 字母，避免 sh/an/en 等 2 字母撞进常见汉字
                min_full_len = 2 if allow_initials else 3
                if len(term) >= min_full_len and _matches_syllable_sequence(
                    spaced_full, term, allow_prefix=(allow_initials or len(term) >= 5)
                ):
                    matched = True
                elif allow_initials and term in init_line:
                    matched = True
        else:
            # 中文、结构化编号/IP/路径/文件名、含数字或带符号词（如 REQ-20261014-0007-SP / c++ / v1.2.3）只认连续原文。
            if term in raw_visible or term in raw_line:
                matched = True

        if not matched:
            return False
        meaningful += 1

    # 全是标点（如 "!!!" / "..."）→ 无命中，列表应为空
    if meaningful == 0:
        return False
    return True


def filter_by_query(items: Iterable, query: str, text_getter) -> list:
    raw_q = str(query or '').strip()
    if not raw_q:
        return list(items)
    q = normalize_query(raw_q)
    if not q:
        return []
    out = []
    for item in items:
        raw = text_getter(item)
        if isinstance(raw, (list, tuple)):
            blob = build_search_blob(*raw)
        else:
            blob = build_search_blob(raw)
        if match_query(blob, q):
            out.append(item)
    return out


def highlight_terms(text: str, query: str) -> str:
    source = text or ''
    spans = find_term_spans(source, query)
    if not spans:
        return source
    parts: list[str] = []
    cursor = 0
    for start, end in spans:
        parts.append(source[cursor:start])
        parts.append(f'【{source[start:end]}】')
        cursor = end
    parts.append(source[cursor:])
    return ''.join(parts)


def find_term_spans(text: str, query: str) -> list[tuple[int, int]]:
    """返回原文中可高亮的 (start, end) 区间（end 不含）。"""
    q = normalize_query(query)
    source = text or ''
    if not q or not source:
        return []
    spans: list[tuple[int, int]] = []
    for term in q.split():
        if not term:
            continue
        # 拼音类查询在原文无对应字符时跳过（避免误高亮）
        if not any('\u4e00' <= c <= '\u9fff' for c in term) and not any(c.isascii() and c.isalnum() for c in term):
            continue
        try:
            pattern = re.compile(re.escape(term), re.IGNORECASE)
        except re.error:
            continue
        for match in pattern.finditer(source):
            spans.append((match.start(), match.end()))
    if not spans:
        return []
    spans.sort()
    merged: list[tuple[int, int]] = [spans[0]]
    for start, end in spans[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


def match_snippet(text: str, query: str, radius: int = 28, max_len: int = 96) -> str:
    """截取首个命中附近片段，并用【】标出关键词，便于列表定位展示。"""
    source = str(text or '').replace('\r\n', '\n').replace('\r', '\n')
    source = re.sub(r'\s+', ' ', source).strip()
    if not source:
        return ''
    spans = find_term_spans(source, query)
    if not spans:
        # 无字面命中（可能是拼音命中元数据）：给开头摘要
        snippet = source[:max_len]
        return (snippet + '…') if len(source) > max_len else snippet
    start, end = spans[0]
    left = max(0, start - radius)
    right = min(len(source), end + radius)
    chunk = source[left:right]
    # 在片段内重新标亮
    marked = highlight_terms(chunk, query)
    prefix = '…' if left > 0 else ''
    suffix = '…' if right < len(source) else ''
    result = f'{prefix}{marked}{suffix}'
    if len(result) > max_len + 8:
        result = result[: max_len + 8] + '…'
    return result


def first_match_line(text: str, query: str) -> tuple[int, str]:
    """返回 (0-based 行号, 行文本)；无命中时 (-1, '')。"""
    source = str(text or '')
    if not source:
        return -1, ''
    lines = source.splitlines() or [source]
    q = normalize_query(query)
    if not q:
        return 0, lines[0] if lines else ''
    for index, line in enumerate(lines):
        if find_term_spans(line, query):
            return index, line
        # 拼音命中：整行 blob
        if match_query(build_search_blob(line), query):
            return index, line
    return -1, ''


def clear_pinyin_cache() -> None:
    pinyin_full.cache_clear()
    pinyin_initials.cache_clear()


def backend_name() -> str:
    if _PYPINYIN:
        return 'pypinyin-local'
    return 'offline-gbk-initials'
