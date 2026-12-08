# -*- coding: utf-8 -*-
"""JSON 与 XML 语法高亮器（适配 Prism 晴空棱镜浅色主题，单行超长自动降级防卡顿）。"""
from __future__ import annotations

import re

from PyQt6.QtGui import QColor, QFont, QSyntaxHighlighter, QTextCharFormat

_MAX_HIGHLIGHT_LINE_LEN = 12_000


def _fmt(color: str, *, bold: bool = False, italic: bool = False) -> QTextCharFormat:
    fmt = QTextCharFormat()
    fmt.setForeground(QColor(color))
    if bold:
        fmt.setFontWeight(QFont.Weight.Bold)
    if italic:
        fmt.setFontItalic(True)
    return fmt


class JsonSyntaxHighlighter(QSyntaxHighlighter):
    """JSON 语法高亮：区分键名、字符串值、数值、布尔、null 与结构标点。"""

    _TOKEN_RE = re.compile(
        r'(?P<key>"(?:\\.|[^"\\])*"(?=\s*:))'
        r'|(?P<string>"(?:\\.|[^"\\])*")'
        r'|(?P<number>-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?)'
        r'|(?P<bool>\b(?:true|false)\b)'
        r'|(?P<null>\bnull\b)'
        r'|(?P<punct>[{}\[\]:,])'
    )

    def __init__(self, document):
        super().__init__(document)
        self._formats = {
            'key': _fmt('#503DBE', bold=True),
            'string': _fmt('#047857'),
            'number': _fmt('#1D4ED8'),
            'bool': _fmt('#B45309', bold=True),
            'null': _fmt('#94A3B8', italic=True),
            'punct': _fmt('#64748B'),
        }

    def highlightBlock(self, text: str) -> None:  # noqa: N802 — Qt API
        if not text or len(text) > _MAX_HIGHLIGHT_LINE_LEN:
            return
        for match in self._TOKEN_RE.finditer(text):
            kind = match.lastgroup
            if kind:
                fmt = self._formats.get(kind)
                if fmt is not None:
                    self.setFormat(match.start(), match.end() - match.start(), fmt)


class XmlSyntaxHighlighter(QSyntaxHighlighter):
    """XML 语法高亮：支持多行注释、CDATA、声明/PI、标签、属性名与属性值、实体转义。"""

    _STATE_NORMAL = 0
    _STATE_COMMENT = 1
    _STATE_CDATA = 2
    _STATE_TAG = 3

    _TAG_START_RE = re.compile(r'<(/?)([A-Za-z_][\w:.-]*)')
    _ATTR_RE = re.compile(r'\b([A-Za-z_][\w:.-]*)\s*=\s*("[^"]*"|\'[^\']*\')')
    _ENTITY_RE = re.compile(r'&(?:#\d+|#x[0-9a-fA-F]+|[A-Za-z_][\w.-]*);')

    def __init__(self, document):
        super().__init__(document)
        self._fmt_bracket = _fmt('#64748B')
        self._fmt_tag = _fmt('#4338CA', bold=True)
        self._fmt_attr_name = _fmt('#0E7490')
        self._fmt_attr_val = _fmt('#047857')
        self._fmt_comment = _fmt('#6B7280', italic=True)
        self._fmt_cdata = _fmt('#B45309')
        self._fmt_pi = _fmt('#7C3AED', italic=True)
        self._fmt_doctype = _fmt('#7C3AED', bold=True)
        self._fmt_entity = _fmt('#9333EA', bold=True)

    def _highlight_tag_interior(self, text: str, start: int, end: int) -> None:
        segment = text[start:end]
        for match in self._ATTR_RE.finditer(segment):
            n_start = start + match.start(1)
            n_len = match.end(1) - match.start(1)
            v_start = start + match.start(2)
            v_len = match.end(2) - match.start(2)
            self.setFormat(n_start, n_len, self._fmt_attr_name)
            self.setFormat(v_start, v_len, self._fmt_attr_val)

    def highlightBlock(self, text: str) -> None:  # noqa: N802 — Qt API
        if not text:
            self.setCurrentBlockState(self.previousBlockState())
            return
        if len(text) > _MAX_HIGHLIGHT_LINE_LEN:
            self.setCurrentBlockState(self._STATE_NORMAL)
            return

        length = len(text)
        pos = 0
        state = self.previousBlockState()
        if state < 0:
            state = self._STATE_NORMAL

        while pos < length:
            if state == self._STATE_COMMENT:
                end = text.find('-->', pos)
                if end == -1:
                    self.setFormat(pos, length - pos, self._fmt_comment)
                    self.setCurrentBlockState(self._STATE_COMMENT)
                    return
                self.setFormat(pos, end + 3 - pos, self._fmt_comment)
                pos = end + 3
                state = self._STATE_NORMAL
                continue

            if state == self._STATE_CDATA:
                end = text.find(']]>', pos)
                if end == -1:
                    self.setFormat(pos, length - pos, self._fmt_cdata)
                    self.setCurrentBlockState(self._STATE_CDATA)
                    return
                self.setFormat(pos, end + 3 - pos, self._fmt_cdata)
                pos = end + 3
                state = self._STATE_NORMAL
                continue

            if state == self._STATE_TAG:
                end = text.find('>', pos)
                if end == -1:
                    self._highlight_tag_interior(text, pos, length)
                    self.setCurrentBlockState(self._STATE_TAG)
                    return
                close_start = end - 1 if end > pos and text[end - 1] == '/' else end
                self._highlight_tag_interior(text, pos, close_start)
                self.setFormat(close_start, end + 1 - close_start, self._fmt_bracket)
                pos = end + 1
                state = self._STATE_NORMAL
                continue

            # STATE_NORMAL
            lt = text.find('<', pos)
            text_end = length if lt == -1 else lt
            if text_end > pos:
                for em in self._ENTITY_RE.finditer(text, pos, text_end):
                    self.setFormat(em.start(), em.end() - em.start(), self._fmt_entity)
            if lt == -1:
                break

            if text.startswith('<!--', lt):
                end = text.find('-->', lt + 4)
                if end == -1:
                    self.setFormat(lt, length - lt, self._fmt_comment)
                    self.setCurrentBlockState(self._STATE_COMMENT)
                    return
                self.setFormat(lt, end + 3 - lt, self._fmt_comment)
                pos = end + 3
                continue

            if text.startswith('<![CDATA[', lt):
                end = text.find(']]>', lt + 9)
                if end == -1:
                    self.setFormat(lt, length - lt, self._fmt_cdata)
                    self.setCurrentBlockState(self._STATE_CDATA)
                    return
                self.setFormat(lt, end + 3 - lt, self._fmt_cdata)
                pos = end + 3
                continue

            if text.startswith('<?', lt):
                end = text.find('?>', lt + 2)
                if end == -1:
                    self.setFormat(lt, length - lt, self._fmt_pi)
                    pos = length
                else:
                    self.setFormat(lt, end + 2 - lt, self._fmt_pi)
                    pos = end + 2
                continue

            if text.startswith('<!', lt):
                end = text.find('>', lt + 2)
                if end == -1:
                    self.setFormat(lt, length - lt, self._fmt_doctype)
                    pos = length
                else:
                    self.setFormat(lt, end + 1 - lt, self._fmt_doctype)
                    pos = end + 1
                continue

            tag_match = self._TAG_START_RE.match(text, lt)
            if not tag_match:
                self.setFormat(lt, 1, self._fmt_bracket)
                pos = lt + 1
                continue

            slash = tag_match.group(1)
            self.setFormat(lt, 1 + len(slash), self._fmt_bracket)
            self.setFormat(tag_match.start(2), tag_match.end(2) - tag_match.start(2), self._fmt_tag)
            after_name = tag_match.end(2)
            end = text.find('>', after_name)
            if end == -1:
                self._highlight_tag_interior(text, after_name, length)
                self.setCurrentBlockState(self._STATE_TAG)
                return
            close_start = end - 1 if end > after_name and text[end - 1] == '/' else end
            self._highlight_tag_interior(text, after_name, close_start)
            self.setFormat(close_start, end + 1 - close_start, self._fmt_bracket)
            pos = end + 1

        self.setCurrentBlockState(self._STATE_NORMAL)
