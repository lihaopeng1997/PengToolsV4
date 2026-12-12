# -*- coding: utf-8 -*-
"""Shared editor presentation for the JSON and XML comparison panels."""
from __future__ import annotations

from PyQt6.QtGui import QColor, QFont, QTextCursor, QTextFormat
from PyQt6.QtWidgets import QTextEdit, QWidget

from ui.foldable_text_edit import FoldablePlainTextEdit


_LINE_BG = {
    'changed': QColor('#FEF6DF'),
    'type_changed': QColor('#F3ECFF'),
    'added': QColor('#E9F9EF'),
    'removed': QColor('#FDECEC'),
}
_INLINE_BG = {
    'changed': QColor('#FDE08D'),
    'type_changed': QColor('#DDD0FF'),
    'added': QColor('#B7F0CC'),
    'removed': QColor('#FBCACA'),
}
_GUTTER_COLOR = {
    'changed': QColor('#D97706'),
    'type_changed': QColor('#7C3AED'),
    'added': QColor('#059669'),
    'removed': QColor('#E11D48'),
}
_ACTIVE_LINE_BG = QColor('#E5DEFF')


def _read_text_file(path: str) -> str:
    for enc in ('utf-8-sig', 'utf-8', 'gb18030', 'gbk'):
        try:
            with open(path, 'r', encoding=enc) as stream:
                return stream.read()
        except UnicodeDecodeError:
            continue
    with open(path, 'r', encoding='utf-8', errors='replace') as stream:
        return stream.read()


class StructuredDiffWidget(QWidget):
    """Both panels supply their own parser, table rows and labels."""

    def set_texts(
        self,
        left_text: str,
        right_text: str,
        *,
        left_label: str = '',
        right_label: str = '',
        auto_compare: bool = True,
    ):
        self._left_source_label = (left_label or '').strip()
        self._right_source_label = (right_label or '').strip()
        self._refresh_side_titles()
        self._setting_text = True
        try:
            self.left_edit.setPlainText(left_text or '')
            self.right_edit.setPlainText(right_text or '')
        finally:
            self._setting_text = False
        if auto_compare and (left_text or '').strip() and (right_text or '').strip():
            self.run_compare()

    def _swap_sides(self):
        left = self.left_edit.toPlainText()
        right = self.right_edit.toPlainText()
        l_lbl, r_lbl = self._left_source_label, self._right_source_label
        self.set_texts(
            right,
            left,
            left_label=r_lbl,
            right_label=l_lbl,
            auto_compare=bool(left.strip() and right.strip()),
        )

    def _recompare_if_ready(self):
        if self.left_edit.toPlainText().strip() and self.right_edit.toPlainText().strip():
            self.run_compare()

    def _clear_highlights(self, *, keep_table: bool = False):
        self.left_edit.set_diff_selections([])
        self.right_edit.set_diff_selections([])
        self.left_edit.set_gutter_markers({})
        self.right_edit.set_gutter_markers({})
        if not keep_table:
            self._result = None
            self._filtered_entries = []
            self._active_entry_idx = -1
            self.diff_table.setRowCount(0)
            self._update_filter_buttons()
            self._update_summary_badge()

    def _apply_editor_highlights(self, *, active_entry):
        if self._result is None:
            return
        self._paint_one_editor(
            self.left_edit,
            self._result.left_line_status,
            self._result.left_inline_spans,
            active_range=(active_entry.left_line, active_entry.left_end_line)
            if (active_entry is not None and active_entry.kind != 'added')
            else None,
        )
        self._paint_one_editor(
            self.right_edit,
            self._result.right_line_status,
            self._result.right_inline_spans,
            active_range=(active_entry.right_line, active_entry.right_end_line)
            if (active_entry is not None and active_entry.kind != 'removed')
            else None,
        )

    @staticmethod
    def _paint_one_editor(
        edit: FoldablePlainTextEdit,
        line_status: dict[int, str],
        inline_spans: dict[int, list[tuple[int, int]]],
        *,
        active_range: tuple[int, int] | None,
    ):
        doc = edit.document()
        sels: list[QTextEdit.ExtraSelection] = []
        gutter: dict[int, QColor] = {}

        for line_1, status in line_status.items():
            block = doc.findBlockByNumber(line_1 - 1)
            if not block.isValid():
                continue
            bg = _LINE_BG.get(status)
            if bg is not None:
                sel = QTextEdit.ExtraSelection()
                sel.format.setBackground(bg)
                sel.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
                cur = QTextCursor(block)
                cur.clearSelection()
                sel.cursor = cur
                sels.append(sel)
            gc = _GUTTER_COLOR.get(status)
            if gc is not None:
                gutter[line_1 - 1] = gc

        # 当前选中的差异区间加重底色，便于视线立即聚焦
        if active_range is not None:
            a_start, a_end = active_range
            if a_start > 0:
                for ln in range(a_start, max(a_start, a_end) + 1):
                    block = doc.findBlockByNumber(ln - 1)
                    if not block.isValid():
                        continue
                    sel = QTextEdit.ExtraSelection()
                    sel.format.setBackground(_ACTIVE_LINE_BG)
                    sel.format.setProperty(QTextFormat.Property.FullWidthSelection, True)
                    cur = QTextCursor(block)
                    cur.clearSelection()
                    sel.cursor = cur
                    sels.append(sel)

        # 行内精确差异片段（位于整行底色之上）
        for line_1, spans in inline_spans.items():
            block = doc.findBlockByNumber(line_1 - 1)
            if not block.isValid():
                continue
            status = line_status.get(line_1, 'changed')
            bg = _INLINE_BG.get(status, _INLINE_BG['changed'])
            base = block.position()
            blen = len(block.text())
            for s, e in spans:
                s_clamped = max(0, min(blen, s))
                e_clamped = max(s_clamped, min(blen, e))
                if e_clamped <= s_clamped:
                    continue
                sel = QTextEdit.ExtraSelection()
                sel.format.setBackground(bg)
                sel.format.setFontWeight(QFont.Weight.Bold)
                cur = QTextCursor(doc)
                cur.setPosition(base + s_clamped)
                cur.setPosition(base + e_clamped, QTextCursor.MoveMode.KeepAnchor)
                sel.cursor = cur
                sels.append(sel)

        edit.set_gutter_markers(gutter)
        edit.set_diff_selections(sels)

    def _focus_diff_row(self, row: int):
        if row < 0 or row >= len(self._filtered_entries):
            return
        self._active_entry_idx = row
        entry = self._filtered_entries[row]
        self.diff_table.blockSignals(True)
        try:
            self.diff_table.selectRow(row)
        finally:
            self.diff_table.blockSignals(False)

        self._apply_editor_highlights(active_entry=entry)
        self._syncing_scroll = True
        try:
            if entry.left_line > 0:
                self.left_edit.scroll_to_line(entry.left_line, center=True)
            if entry.right_line > 0:
                self.right_edit.scroll_to_line(entry.right_line, center=True)
        finally:
            self._syncing_scroll = False
        self._update_summary_badge()
