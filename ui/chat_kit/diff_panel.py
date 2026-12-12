# -*- coding: utf-8 -*-
"""Codex-style workspace file changes list and unified / side-by-side diff viewer."""

from __future__ import annotations

import os

from PyQt6.QtCore import QRect, QSize, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QPainter,
    QTextCharFormat,
    QTextCursor,
    QTextFormat,
    QTextOption,
)
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from tools.workbench.workspace_changes import (
    DiffLine,
    FileChangeEntry,
    SplitDiffRow,
    WorkspaceChangeSummary,
    _norm_rel,
)
from ui.design_system import apply_button, mono_font
from ui.dialog_buttons import clamp_dialog_geometry
from ui.file_icons import file_type_icon


# Prism calm light diff palette (high contrast, clean GitHub / Codex desktop feel)
_DIFF_COLORS = {
    'add_bg': QColor('#EBFBEF'),
    'add_inline': QColor('#B7F0C5'),
    'add_gutter': QColor('#D6F5DE'),
    'add_fg': QColor('#15803D'),
    'del_bg': QColor('#FFF1F2'),
    'del_inline': QColor('#FECDD3'),
    'del_gutter': QColor('#FFE0E3'),
    'del_fg': QColor('#BE123C'),
    'hunk_bg': QColor('#F2EEFB'),
    'hunk_gutter': QColor('#E7E0F9'),
    'hunk_fg': QColor('#5B47C8'),
    'empty_bg': QColor('#F6F5FA'),
    'gutter_bg': QColor('#FAF9FD'),
    'gutter_border': QColor('#EAE5F5'),
    'gutter_fg': QColor('#8B85A3'),
    'text_fg': QColor('#262438'),
}


def _format_size(num_bytes: int) -> str:
    n = max(0, int(num_bytes or 0))
    if n >= 1024 * 1024:
        return f'{n / (1024 * 1024):.1f} MB'
    if n >= 1024:
        return f'{n / 1024:.1f} KB'
    return f'{n} B'


def _status_style(status: str) -> tuple[str, str, str]:
    """Return (badge_letter, fg_hex, bg_hex)."""
    code = str(status or 'M').upper()
    if code == 'A':
        return 'A', '#15803D', '#E6F9EC'
    if code == 'D':
        return 'D', '#BE123C', '#FFE8EC'
    return 'M', '#B45309', '#FEF3C7'


class _UnifiedGutter(QWidget):
    def __init__(self, editor: '_UnifiedDiffEditor'):
        super().__init__(editor)
        self._editor = editor

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(self._editor.gutter_width(), 0)

    def paintEvent(self, event) -> None:  # noqa: N802
        self._editor.paint_gutter(event)


class _UnifiedDiffEditor(QPlainTextEdit):
    """Read-only unified diff viewer with dual line-number gutter, +/- signs, and inline spans."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName('agent-diff-editor')
        self.setReadOnly(True)
        self.setUndoRedoEnabled(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setFont(mono_font())
        self._lines: list[DiffLine] = []
        self._gutter = _UnifiedGutter(self)
        self.blockCountChanged.connect(self._update_gutter_margin)
        self.updateRequest.connect(self._update_gutter_area)
        self._update_gutter_margin()

    def gutter_width(self) -> int:
        max_no = 99
        for row in self._lines:
            if row.old_lineno and row.old_lineno > max_no:
                max_no = row.old_lineno
            if row.new_lineno and row.new_lineno > max_no:
                max_no = row.new_lineno
        digits = max(3, len(str(max_no)))
        col_w = self.fontMetrics().horizontalAdvance('9') * digits + 10
        return col_w * 2 + 22

    def _update_gutter_margin(self) -> None:
        self.setViewportMargins(self.gutter_width(), 0, 0, 0)

    def _update_gutter_area(self, rect: QRect, dy: int) -> None:
        if dy:
            self._gutter.scroll(0, dy)
        else:
            self._gutter.update(0, rect.y(), self._gutter.width(), rect.height())
        if rect.contains(self.viewport().rect()):
            self._update_gutter_margin()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        cr = self.contentsRect()
        self._gutter.setGeometry(QRect(cr.left(), cr.top(), self.gutter_width(), cr.height()))

    def set_diff_lines(self, lines: list[DiffLine]) -> None:
        self._lines = list(lines or ())
        self.setPlainText('\n'.join(row.text for row in self._lines))
        self._update_gutter_margin()
        self._apply_selections()
        self.moveCursor(QTextCursor.MoveOperation.Start)
        self._gutter.update()

    def _apply_selections(self) -> None:
        selections: list[QTextEdit.ExtraSelection] = []
        doc = self.document()
        for idx, row in enumerate(self._lines):
            block = doc.findBlockByNumber(idx)
            if not block.isValid():
                continue
            if row.kind in ('add', 'del', 'hunk'):
                sel = QTextEdit.ExtraSelection()
                fmt = QTextCharFormat()
                fmt.setProperty(QTextFormat.Property.FullWidthSelection, True)
                if row.kind == 'add':
                    fmt.setBackground(_DIFF_COLORS['add_bg'])
                elif row.kind == 'del':
                    fmt.setBackground(_DIFF_COLORS['del_bg'])
                else:
                    fmt.setBackground(_DIFF_COLORS['hunk_bg'])
                    fmt.setForeground(_DIFF_COLORS['hunk_fg'])
                    fmt.setFontWeight(QFont.Weight.DemiBold)
                sel.format = fmt
                cursor = QTextCursor(block)
                cursor.clearSelection()
                sel.cursor = cursor
                selections.append(sel)

            if row.spans and row.kind in ('add', 'del'):
                inline_bg = _DIFF_COLORS['add_inline'] if row.kind == 'add' else _DIFF_COLORS['del_inline']
                block_pos = block.position()
                block_len = len(block.text())
                for start, end in row.spans:
                    s = max(0, min(block_len, int(start)))
                    e = max(s, min(block_len, int(end)))
                    if e <= s:
                        continue
                    isel = QTextEdit.ExtraSelection()
                    ifmt = QTextCharFormat()
                    ifmt.setBackground(inline_bg)
                    isel.format = ifmt
                    ic = QTextCursor(doc)
                    ic.setPosition(block_pos + s)
                    ic.setPosition(block_pos + e, QTextCursor.MoveMode.KeepAnchor)
                    isel.cursor = ic
                    selections.append(isel)
        self.setExtraSelections(selections)

    def paint_gutter(self, event) -> None:
        painter = QPainter(self._gutter)
        painter.fillRect(event.rect(), _DIFF_COLORS['gutter_bg'])
        gw = self._gutter.width()
        col_w = (gw - 22) // 2

        block = self.firstVisibleBlock()
        block_num = block.blockNumber()
        top = round(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
        bottom = top + round(self.blockBoundingRect(block).height())
        fm = self.fontMetrics()

        while block.isValid() and top <= event.rect().bottom():
            if block.isVisible() and bottom >= event.rect().top():
                h = max(1, bottom - top)
                row = self._lines[block_num] if 0 <= block_num < len(self._lines) else None
                kind = row.kind if row is not None else 'context'
                if kind == 'add':
                    painter.fillRect(0, top, gw, h, _DIFF_COLORS['add_gutter'])
                elif kind == 'del':
                    painter.fillRect(0, top, gw, h, _DIFF_COLORS['del_gutter'])
                elif kind == 'hunk':
                    painter.fillRect(0, top, gw, h, _DIFF_COLORS['hunk_gutter'])

                if row is not None:
                    painter.setFont(self.font())
                    painter.setPen(_DIFF_COLORS['gutter_fg'])
                    if row.old_lineno is not None:
                        painter.drawText(
                            2, top, col_w - 6, h,
                            int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                            str(row.old_lineno),
                        )
                    if row.new_lineno is not None:
                        painter.drawText(
                            col_w + 2, top, col_w - 6, h,
                            int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                            str(row.new_lineno),
                        )
                    sign = '+' if kind == 'add' else ('-' if kind == 'del' else '')
                    if sign:
                        painter.setPen(_DIFF_COLORS['add_fg'] if kind == 'add' else _DIFF_COLORS['del_fg'])
                        painter.drawText(
                            col_w * 2, top, 20, h,
                            int(Qt.AlignmentFlag.AlignCenter),
                            sign,
                        )
            block = block.next()
            top = bottom
            bottom = top + round(self.blockBoundingRect(block).height())
            block_num += 1

        painter.setPen(_DIFF_COLORS['gutter_border'])
        painter.drawLine(gw - 1, event.rect().top(), gw - 1, event.rect().bottom())
        painter.end()


class _SingleSideGutter(QWidget):
    def __init__(self, editor: '_SideDiffEditor'):
        super().__init__(editor)
        self._editor = editor

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(self._editor.gutter_width(), 0)

    def paintEvent(self, event) -> None:  # noqa: N802
        self._editor.paint_gutter(event)


class _SideDiffEditor(QPlainTextEdit):
    """One side (Before or After) of the side-by-side split diff viewer."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName('agent-diff-editor')
        self.setReadOnly(True)
        self.setUndoRedoEnabled(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setFont(mono_font())
        self._rows: list[tuple[int | None, str, str, tuple[tuple[int, int], ...]]] = []
        self._gutter = _SingleSideGutter(self)
        self.blockCountChanged.connect(self._update_gutter_margin)
        self.updateRequest.connect(self._update_gutter_area)
        self._update_gutter_margin()

    def gutter_width(self) -> int:
        max_no = max((r[0] or 0 for r in self._rows), default=99)
        digits = max(3, len(str(max(99, max_no))))
        return self.fontMetrics().horizontalAdvance('9') * digits + 18

    def _update_gutter_margin(self) -> None:
        self.setViewportMargins(self.gutter_width(), 0, 0, 0)

    def _update_gutter_area(self, rect: QRect, dy: int) -> None:
        if dy:
            self._gutter.scroll(0, dy)
        else:
            self._gutter.update(0, rect.y(), self._gutter.width(), rect.height())
        if rect.contains(self.viewport().rect()):
            self._update_gutter_margin()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        cr = self.contentsRect()
        self._gutter.setGeometry(QRect(cr.left(), cr.top(), self.gutter_width(), cr.height()))

    def set_side_rows(self, rows: list[tuple[int | None, str, str, tuple[tuple[int, int], ...]]]) -> None:
        self._rows = list(rows or ())
        self.setPlainText('\n'.join(r[1] for r in self._rows))
        self._update_gutter_margin()
        selections: list[QTextEdit.ExtraSelection] = []
        doc = self.document()
        for idx, (_lineno, _text, kind, spans) in enumerate(self._rows):
            block = doc.findBlockByNumber(idx)
            if not block.isValid():
                continue
            if kind in ('add', 'del', 'empty', 'hunk'):
                sel = QTextEdit.ExtraSelection()
                fmt = QTextCharFormat()
                fmt.setProperty(QTextFormat.Property.FullWidthSelection, True)
                if kind == 'add':
                    fmt.setBackground(_DIFF_COLORS['add_bg'])
                elif kind == 'del':
                    fmt.setBackground(_DIFF_COLORS['del_bg'])
                elif kind == 'empty':
                    fmt.setBackground(_DIFF_COLORS['empty_bg'])
                else:
                    fmt.setBackground(_DIFF_COLORS['hunk_bg'])
                    fmt.setForeground(_DIFF_COLORS['hunk_fg'])
                    fmt.setFontWeight(QFont.Weight.DemiBold)
                sel.format = fmt
                c = QTextCursor(block)
                c.clearSelection()
                sel.cursor = c
                selections.append(sel)
            if spans and kind in ('add', 'del'):
                bg = _DIFF_COLORS['add_inline'] if kind == 'add' else _DIFF_COLORS['del_inline']
                bpos = block.position()
                blen = len(block.text())
                for start, end in spans:
                    s = max(0, min(blen, int(start)))
                    e = max(s, min(blen, int(end)))
                    if e <= s:
                        continue
                    isel = QTextEdit.ExtraSelection()
                    ifmt = QTextCharFormat()
                    ifmt.setBackground(bg)
                    isel.format = ifmt
                    ic = QTextCursor(doc)
                    ic.setPosition(bpos + s)
                    ic.setPosition(bpos + e, QTextCursor.MoveMode.KeepAnchor)
                    isel.cursor = ic
                    selections.append(isel)
        self.setExtraSelections(selections)
        self.moveCursor(QTextCursor.MoveOperation.Start)
        self._gutter.update()

    def paint_gutter(self, event) -> None:
        painter = QPainter(self._gutter)
        painter.fillRect(event.rect(), _DIFF_COLORS['gutter_bg'])
        gw = self._gutter.width()
        block = self.firstVisibleBlock()
        block_num = block.blockNumber()
        top = round(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
        bottom = top + round(self.blockBoundingRect(block).height())
        while block.isValid() and top <= event.rect().bottom():
            if block.isVisible() and bottom >= event.rect().top():
                h = max(1, bottom - top)
                row = self._rows[block_num] if 0 <= block_num < len(self._rows) else None
                kind = row[2] if row is not None else 'context'
                if kind == 'add':
                    painter.fillRect(0, top, gw, h, _DIFF_COLORS['add_gutter'])
                elif kind == 'del':
                    painter.fillRect(0, top, gw, h, _DIFF_COLORS['del_gutter'])
                elif kind == 'hunk':
                    painter.fillRect(0, top, gw, h, _DIFF_COLORS['hunk_gutter'])
                elif kind == 'empty':
                    painter.fillRect(0, top, gw, h, _DIFF_COLORS['empty_bg'])
                if row is not None and row[0] is not None:
                    painter.setFont(self.font())
                    painter.setPen(_DIFF_COLORS['gutter_fg'])
                    painter.drawText(
                        2, top, gw - 8, h,
                        int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                        str(row[0]),
                    )
            block = block.next()
            top = bottom
            bottom = top + round(self.blockBoundingRect(block).height())
            block_num += 1
        painter.setPen(_DIFF_COLORS['gutter_border'])
        painter.drawLine(gw - 1, event.rect().top(), gw - 1, event.rect().bottom())
        painter.end()


class _SplitDiffView(QWidget):
    """Synchronized left (Before) / right (After) split diff viewer."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._syncing = False
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        splitter = QSplitter(Qt.Orientation.Horizontal, self)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(4)

        left_wrap = QWidget(splitter)
        ll = QVBoxLayout(left_wrap)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(0)
        self.left_header = QLabel('变更前', left_wrap)
        self.left_header.setObjectName('agent-diff-split-head')
        self.left_edit = _SideDiffEditor(left_wrap)
        ll.addWidget(self.left_header)
        ll.addWidget(self.left_edit, 1)

        right_wrap = QWidget(splitter)
        rl = QVBoxLayout(right_wrap)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(0)
        self.right_header = QLabel('变更后', right_wrap)
        self.right_header.setObjectName('agent-diff-split-head')
        self.right_edit = _SideDiffEditor(right_wrap)
        rl.addWidget(self.right_header)
        rl.addWidget(self.right_edit, 1)

        splitter.setSizes([400, 400])
        root.addWidget(splitter, 1)

        self.left_edit.verticalScrollBar().valueChanged.connect(
            lambda val: self._sync_scroll(self.right_edit.verticalScrollBar(), val)
        )
        self.right_edit.verticalScrollBar().valueChanged.connect(
            lambda val: self._sync_scroll(self.left_edit.verticalScrollBar(), val)
        )
        self.left_edit.horizontalScrollBar().valueChanged.connect(
            lambda val: self._sync_scroll(self.right_edit.horizontalScrollBar(), val)
        )
        self.right_edit.horizontalScrollBar().valueChanged.connect(
            lambda val: self._sync_scroll(self.left_edit.horizontalScrollBar(), val)
        )

    def _sync_scroll(self, target_bar, value: int) -> None:
        if self._syncing:
            return
        self._syncing = True
        try:
            target_bar.setValue(value)
        finally:
            self._syncing = False

    def set_split_rows(self, rows: list[SplitDiffRow]) -> None:
        left_rows = [(r.old_lineno, r.old_text, r.old_kind, r.old_spans) for r in (rows or ())]
        right_rows = [(r.new_lineno, r.new_text, r.new_kind, r.new_spans) for r in (rows or ())]
        self.left_edit.set_side_rows(left_rows)
        self.right_edit.set_side_rows(right_rows)


class _ChangedFileRowWidget(QWidget):
    """Codex-style compact file row: icon + M/A/D badge + filename/dir + Agent pill + +N/-M."""

    def __init__(self, entry: FileChangeEntry, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName('agent-change-file-row')
        lay = QHBoxLayout(self)
        lay.setContentsMargins(6, 4, 8, 4)
        lay.setSpacing(6)

        ico = QLabel(self)
        ico.setPixmap(file_type_icon(entry.rel_path, is_dir=False).pixmap(QSize(15, 15)))
        ico.setFixedSize(16, 16)
        ico.setStyleSheet('background: transparent; border: none;')
        lay.addWidget(ico, 0, Qt.AlignmentFlag.AlignVCenter)

        letter, fg, bg = _status_style(entry.status)
        st_lbl = QLabel(letter, self)
        st_lbl.setFixedSize(18, 18)
        st_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        st_lbl.setStyleSheet(
            f'QLabel {{ background: {bg}; color: {fg}; border-radius: 4px; '
            f'font-size: 10.5px; font-weight: 700; }}'
        )
        lay.addWidget(st_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(0)
        name_lbl = QLabel(entry.display_name, self)
        name_lbl.setStyleSheet('color: #262438; font-size: 12px; font-weight: 600; background: transparent;')
        name_lbl.setMinimumWidth(0)
        text_col.addWidget(name_lbl)
        if entry.parent_dir:
            dir_lbl = QLabel(entry.parent_dir, self)
            dir_lbl.setStyleSheet('color: #7A7592; font-size: 10.5px; background: transparent;')
            dir_lbl.setMinimumWidth(0)
            text_col.addWidget(dir_lbl)
        lay.addLayout(text_col, 1)

        if entry.is_agent_touched:
            tag = QLabel('Agent', self)
            tag.setStyleSheet(
                'QLabel { background: #EEE9FF; color: #5B47C8; border-radius: 4px; '
                'padding: 1px 5px; font-size: 10px; font-weight: 600; }'
            )
            lay.addWidget(tag, 0, Qt.AlignmentFlag.AlignVCenter)

        if entry.is_binary:
            b_lbl = QLabel('图片' if entry.is_image else '二进制', self)
            b_lbl.setStyleSheet('color: #7A7592; font-size: 10.5px; background: transparent;')
            lay.addWidget(b_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        else:
            if entry.added > 0:
                add_lbl = QLabel(f'+{entry.added}', self)
                add_lbl.setStyleSheet('color: #15803D; font-size: 11px; font-weight: 700; background: transparent;')
                lay.addWidget(add_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
            if entry.removed > 0:
                del_lbl = QLabel(f'-{entry.removed}', self)
                del_lbl.setStyleSheet('color: #BE123C; font-size: 11px; font-weight: 700; background: transparent;')
                lay.addWidget(del_lbl, 0, Qt.AlignmentFlag.AlignVCenter)


class DiffInspectorDialog(QDialog):
    """Spacious full-screen Codex-style modal diff reviewer for inspecting large file changes."""

    def __init__(
        self,
        summary: WorkspaceChangeSummary,
        *,
        initial_rel: str = '',
        split_mode: bool = True,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setObjectName('agent-diff-modal')
        self.setWindowTitle('工作区变更审查 · Diff')
        clamp_dialog_geometry(self, 1180, 760, min_width=760, min_height=500)
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 12)
        root.setSpacing(8)
        self.panel = WorkspaceChangesWidget(self, allow_expand=False, default_split=split_mode)
        self.panel.set_summary(summary, select_rel=initial_rel)
        root.addWidget(self.panel, 1)


class WorkspaceChangesWidget(QWidget):
    """Codex-style changed files list + unified/split diff viewer for Agent Workbench."""

    refresh_requested = pyqtSignal()
    more_requested = pyqtSignal()
    open_file_requested = pyqtSignal(str)
    reveal_file_requested = pyqtSignal(str)
    rollback_run_requested = pyqtSignal(str)

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        language: str = 'zh',
        allow_expand: bool = True,
        default_split: bool = False,
    ):
        super().__init__(parent)
        self.setObjectName('agent-changes-widget')
        self._language = language
        self._allow_expand = bool(allow_expand)
        self._split_mode = bool(default_split)
        self._agent_only = False
        self._summary = WorkspaceChangeSummary(workspace_dir='')
        self._visible_entries: list[FileChangeEntry] = []
        self._current_entry: FileChangeEntry | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(6)

        # Top control bar split into 2 compact rows so narrow right-hand inspector panes
        # never squish action buttons ("分栏" / "刷新" / "放大") below their text width.
        top_status = QHBoxLayout()
        top_status.setContentsMargins(2, 0, 2, 0)
        top_status.setSpacing(6)

        self.summary_label = QLabel('暂无变更', self)
        self.summary_label.setObjectName('agent-changes-summary')
        top_status.addWidget(self.summary_label, 0)

        self.added_pill = QLabel('', self)
        self.added_pill.setObjectName('agent-diff-stat-add')
        self.added_pill.hide()
        top_status.addWidget(self.added_pill, 0)

        self.removed_pill = QLabel('', self)
        self.removed_pill.setObjectName('agent-diff-stat-del')
        self.removed_pill.hide()
        top_status.addWidget(self.removed_pill, 0)

        self.vcs_pill = QLabel('', self)
        self.vcs_pill.setObjectName('agent-changes-vcs-pill')
        self.vcs_pill.hide()
        top_status.addWidget(self.vcs_pill, 0)
        top_status.addStretch(1)
        root.addLayout(top_status)

        top_actions = QHBoxLayout()
        top_actions.setContentsMargins(2, 0, 2, 0)
        top_actions.setSpacing(6)

        self.agent_filter_btn = QPushButton('仅 Agent', self)
        self.agent_filter_btn.setObjectName('agent-diff-mini-btn')
        self.agent_filter_btn.setCheckable(True)
        self.agent_filter_btn.setFixedHeight(24)
        self.agent_filter_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.agent_filter_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.agent_filter_btn.clicked.connect(self._toggle_agent_filter)
        self.agent_filter_btn.hide()
        top_actions.addWidget(self.agent_filter_btn, 0)

        self.more_btn = QPushButton(self)
        self.more_btn.setObjectName('agent-diff-mini-btn')
        self.more_btn.clicked.connect(self.more_requested.emit)
        self.more_btn.hide()
        top_actions.addWidget(self.more_btn)
        top_actions.addStretch(1)

        self.mode_btn = QPushButton('分栏' if not self._split_mode else '统一', self)
        self.mode_btn.setObjectName('agent-diff-mini-btn')
        self.mode_btn.setFixedHeight(24)
        self.mode_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.mode_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mode_btn.setToolTip('切换统一差异 / 左右分栏对比')
        self.mode_btn.clicked.connect(self._toggle_view_mode)
        top_actions.addWidget(self.mode_btn, 0)

        self.refresh_btn = QPushButton('刷新', self)
        self.refresh_btn.setObjectName('agent-diff-mini-btn')
        self.refresh_btn.setFixedHeight(24)
        self.refresh_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refresh_btn.setToolTip('重新扫描工作区文件变动')
        self.refresh_btn.clicked.connect(self.refresh_requested.emit)
        top_actions.addWidget(self.refresh_btn, 0)

        self.expand_btn = QPushButton('放大', self)
        self.expand_btn.setObjectName('agent-diff-mini-btn')
        self.expand_btn.setFixedHeight(24)
        self.expand_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.expand_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.expand_btn.setToolTip('在宽屏弹窗中审查完整差异')
        self.expand_btn.clicked.connect(self._open_fullscreen_modal)
        if not self._allow_expand:
            self.expand_btn.hide()
        top_actions.addWidget(self.expand_btn, 0)
        root.addLayout(top_actions)

        # Main vertical splitter: changed files list (top) + diff viewer (bottom)
        self.splitter = QSplitter(Qt.Orientation.Vertical, self)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(8)

        self.file_list = QListWidget(self.splitter)
        self.file_list.setObjectName('agent-changes-list')
        self.file_list.setSpacing(2)
        self.file_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.file_list.currentRowChanged.connect(self._on_file_selected)
        self.splitter.addWidget(self.file_list)

        # Bottom diff detail container
        detail = QFrame(self.splitter)
        detail.setObjectName('agent-diff-detail-card')
        dl = QVBoxLayout(detail)
        dl.setContentsMargins(0, 0, 0, 0)
        dl.setSpacing(0)

        file_bar = QFrame(detail)
        file_bar.setObjectName('agent-diff-file-bar')
        fbl = QHBoxLayout(file_bar)
        fbl.setContentsMargins(8, 5, 8, 5)
        fbl.setSpacing(6)

        self.active_file_label = QLabel('', file_bar)
        self.active_file_label.setObjectName('agent-diff-file-path')
        self.active_file_label.setMinimumWidth(0)
        self.active_file_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        fbl.addWidget(self.active_file_label, 1)

        self.copy_patch_btn = QPushButton('复制 Diff', file_bar)
        self.copy_patch_btn.setObjectName('agent-diff-mini-btn')
        self.copy_patch_btn.setFixedHeight(22)
        self.copy_patch_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.copy_patch_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_patch_btn.clicked.connect(self._copy_current_patch)
        fbl.addWidget(self.copy_patch_btn, 0)

        self.open_btn = QPushButton('打开', file_bar)
        self.open_btn.setObjectName('agent-diff-mini-btn')
        self.open_btn.setFixedHeight(22)
        self.open_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_btn.clicked.connect(self._emit_open_current)
        fbl.addWidget(self.open_btn, 0)

        self.reveal_btn = QPushButton('定位', file_bar)
        self.reveal_btn.setObjectName('agent-diff-mini-btn')
        self.reveal_btn.setFixedHeight(22)
        self.reveal_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.reveal_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reveal_btn.clicked.connect(self._emit_reveal_current)
        fbl.addWidget(self.reveal_btn, 0)

        self.undo_btn = QPushButton('撤销该轮', file_bar)
        self.undo_btn.setObjectName('agent-diff-undo-btn')
        self.undo_btn.setFixedHeight(22)
        self.undo_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.undo_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.undo_btn.clicked.connect(self._emit_rollback_current)
        self.undo_btn.hide()
        fbl.addWidget(self.undo_btn, 0)

        self.file_bar = file_bar
        dl.addWidget(file_bar)

        self.stack = QStackedWidget(detail)
        self.unified_view = _UnifiedDiffEditor(self.stack)
        self.split_view = _SplitDiffView(self.stack)

        # Page 2: Binary / image summary
        self.binary_page = QWidget(self.stack)
        bl = QVBoxLayout(self.binary_page)
        bl.setContentsMargins(16, 20, 16, 20)
        bl.setSpacing(10)
        bl.addStretch(1)
        self.binary_info = QLabel('', self.binary_page)
        self.binary_info.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.binary_info.setWordWrap(True)
        self.binary_info.setObjectName('field-hint')
        bl.addWidget(self.binary_info)
        bin_btns = QHBoxLayout()
        bin_btns.addStretch(1)
        self.binary_preview_btn = QPushButton('查看大图', self.binary_page)
        apply_button(self.binary_preview_btn, 'primary', compact=True)
        self.binary_preview_btn.clicked.connect(self._preview_current_image)
        self.binary_preview_btn.hide()
        bin_btns.addWidget(self.binary_preview_btn)
        self.binary_open_btn = QPushButton('打开文件', self.binary_page)
        apply_button(self.binary_open_btn, 'secondary', compact=True)
        self.binary_open_btn.clicked.connect(self._emit_open_current)
        bin_btns.addWidget(self.binary_open_btn)
        bin_btns.addStretch(1)
        bl.addLayout(bin_btns)
        bl.addStretch(1)

        # Page 3: Empty state
        self.empty_page = QWidget(self.stack)
        el = QVBoxLayout(self.empty_page)
        el.setContentsMargins(16, 24, 16, 24)
        self.empty_label = QLabel('工作区干净，暂无文件变动。\n当 Agent 修改文件或本地 Git/SVN 产生改动时，将在此实时展示差异。', self.empty_page)
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setWordWrap(True)
        self.empty_label.setObjectName('field-hint')
        el.addStretch(1)
        el.addWidget(self.empty_label)
        el.addStretch(1)

        self.stack.addWidget(self.unified_view)  # 0
        self.stack.addWidget(self.split_view)    # 1
        self.stack.addWidget(self.binary_page)   # 2
        self.stack.addWidget(self.empty_page)    # 3
        dl.addWidget(self.stack, 1)

        self.splitter.addWidget(detail)
        self.splitter.setSizes([180, 420])
        root.addWidget(self.splitter, 1)

        self._render_empty()

    @property
    def summary(self) -> WorkspaceChangeSummary:
        return self._summary

    def set_language(self, language: str) -> None:
        self._language = language
        zh = language == 'zh'
        self.refresh_btn.setText('刷新' if zh else 'Refresh')
        self.expand_btn.setText('放大' if zh else 'Expand')
        self.agent_filter_btn.setText('仅 Agent' if zh else 'Agent only')
        self.copy_patch_btn.setText('复制 Diff' if zh else 'Copy diff')
        self.open_btn.setText('打开' if zh else 'Open')
        self.reveal_btn.setText('定位' if zh else 'Locate')
        self.undo_btn.setText('撤销该轮' if zh else 'Undo run')
        self._sync_mode_btn_label()
        self._refresh_header_stats()

    def set_loading(self, loading: bool) -> None:
        zh = self._language == 'zh'
        self.refresh_btn.setEnabled(not loading)
        self.more_btn.setEnabled(not loading)
        if loading and not self._visible_entries:
            self.summary_label.setText('正在扫描变更…' if zh else 'Scanning changes…')

    def set_summary(self, summary: WorkspaceChangeSummary, *, select_rel: str = '') -> None:
        self._summary = summary or WorkspaceChangeSummary(workspace_dir='')
        prev_rel = select_rel or (self._current_entry.rel_path if self._current_entry is not None else '')
        has_both = bool(self._summary.agent_file_count > 0 and self._summary.agent_file_count < len(self._summary.entries))
        self.agent_filter_btn.setVisible(has_both)
        if not has_both and self._agent_only:
            self._agent_only = False
            self.agent_filter_btn.setChecked(False)
        self._rebuild_list(select_rel=prev_rel)

    def select_file(self, rel_path: str) -> bool:
        target = os.path.normcase(_norm_rel(rel_path))
        if not target:
            return False
        for idx, entry in enumerate(self._visible_entries):
            if os.path.normcase(entry.rel_path) == target:
                self.file_list.setCurrentRow(idx)
                return True
        # If filtered out by agent_only, switch back to all
        if self._agent_only:
            self._agent_only = False
            self.agent_filter_btn.setChecked(False)
            self._rebuild_list(select_rel=rel_path)
            for idx, entry in enumerate(self._visible_entries):
                if os.path.normcase(entry.rel_path) == target:
                    self.file_list.setCurrentRow(idx)
                    return True
        return False

    def _toggle_agent_filter(self) -> None:
        self._agent_only = self.agent_filter_btn.isChecked()
        prev = self._current_entry.rel_path if self._current_entry else ''
        self._rebuild_list(select_rel=prev)

    def _toggle_view_mode(self) -> None:
        self._split_mode = not self._split_mode
        self._sync_mode_btn_label()
        if self._current_entry is not None:
            self._render_entry(self._current_entry)

    def _sync_mode_btn_label(self) -> None:
        zh = self._language == 'zh'
        self.mode_btn.setText(('统一' if self._split_mode else '分栏') if zh else ('Unified' if self._split_mode else 'Split'))

    def _refresh_header_stats(self) -> None:
        zh = self._language == 'zh'
        remaining = self._summary.remaining_candidates
        self.more_btn.setVisible(remaining > 0)
        self.more_btn.setText(f'继续扫描（余 {remaining}）' if zh else f'Scan more ({remaining} left)')
        entries = self._visible_entries
        count = len(entries)
        added = sum(e.added for e in entries)
        removed = sum(e.removed for e in entries)
        if count == 0:
            self.summary_label.setText('暂无变更' if zh else 'No changes')
            self.added_pill.hide()
            self.removed_pill.hide()
        else:
            label = f'{count} 个文件变更' if zh else f'{count} changed'
            if remaining:
                label += ' · 部分' if zh else ' · partial'
            self.summary_label.setText(label)
            self.added_pill.setText(f'+{added}')
            self.added_pill.setVisible(added > 0)
            self.removed_pill.setText(f'-{removed}')
            self.removed_pill.setVisible(removed > 0)
        vcs = (self._summary.vcs_kind or '').upper()
        if vcs:
            self.vcs_pill.setText(vcs)
            self.vcs_pill.show()
        else:
            self.vcs_pill.hide()

    def _rebuild_list(self, *, select_rel: str = '') -> None:
        self.file_list.blockSignals(True)
        self.file_list.clear()
        if self._agent_only:
            entries = [e for e in self._summary.entries if e.is_agent_touched]
        else:
            entries = list(self._summary.entries)
        self._visible_entries = entries

        target_norm = os.path.normcase(_norm_rel(select_rel))
        selected_idx = -1
        for idx, entry in enumerate(entries):
            item = QListWidgetItem(self.file_list)
            row_w = _ChangedFileRowWidget(entry, self.file_list)
            item.setSizeHint(QSize(0, max(36, row_w.sizeHint().height())))
            item.setToolTip(f'{entry.rel_path}  (+{entry.added} / -{entry.removed})')
            self.file_list.addItem(item)
            self.file_list.setItemWidget(item, row_w)
            if target_norm and os.path.normcase(entry.rel_path) == target_norm:
                selected_idx = idx

        self.file_list.blockSignals(False)
        self._refresh_header_stats()
        if not entries:
            self._current_entry = None
            self._render_empty()
            return
        row_to_pick = selected_idx if selected_idx >= 0 else 0
        self.file_list.setCurrentRow(row_to_pick)
        self._on_file_selected(row_to_pick)

    def _render_empty(self) -> None:
        self.file_bar.hide()
        self.stack.setCurrentIndex(3)

    def _on_file_selected(self, row: int) -> None:
        if row < 0 or row >= len(self._visible_entries):
            self._current_entry = None
            self._render_empty()
            return
        entry = self._visible_entries[row]
        self._current_entry = entry
        self._render_entry(entry)

    def _render_entry(self, entry: FileChangeEntry) -> None:
        self.file_bar.show()
        self.active_file_label.setText(entry.rel_path)
        self.active_file_label.setToolTip(entry.rel_path)
        self.copy_patch_btn.setVisible(bool(entry.unified_patch))
        self.undo_btn.setVisible(bool(entry.run_id))

        if entry.is_binary:
            parts = [entry.note or ('图片文件' if entry.is_image else '二进制文件')]
            if entry.before_size or entry.after_size:
                parts.append(f'{_format_size(entry.before_size)} → {_format_size(entry.after_size)}')
            self.binary_info.setText('\n'.join(parts))
            self.binary_preview_btn.setVisible(bool(entry.is_image))
            self.stack.setCurrentIndex(2)
            return

        if not entry.diff_lines:
            self.binary_info.setText('文件内容无文本行差异。')
            self.binary_preview_btn.hide()
            self.stack.setCurrentIndex(2)
            return

        if self._split_mode:
            self.split_view.set_split_rows(entry.split_rows)
            self.stack.setCurrentIndex(1)
        else:
            self.unified_view.set_diff_lines(entry.diff_lines)
            self.stack.setCurrentIndex(0)

    def _copy_current_patch(self) -> None:
        if self._current_entry is None or not self._current_entry.unified_patch:
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(self._current_entry.unified_patch)
            orig = self.copy_patch_btn.text()
            self.copy_patch_btn.setText('已复制')
            QTimer.singleShot(1200, lambda: self.copy_patch_btn.setText(orig))

    def _emit_open_current(self) -> None:
        if self._current_entry is not None:
            self.open_file_requested.emit(self._current_entry.rel_path)

    def _emit_reveal_current(self) -> None:
        if self._current_entry is not None:
            self.reveal_file_requested.emit(self._current_entry.rel_path)

    def _emit_rollback_current(self) -> None:
        if self._current_entry is not None and self._current_entry.run_id:
            self.rollback_run_requested.emit(self._current_entry.run_id)

    def _preview_current_image(self) -> None:
        if self._current_entry is None or not self._current_entry.is_image:
            return
        from ui.chat_kit.attachments import open_attachment_preview
        open_attachment_preview(
            self.window(),
            {
                'kind': 'image',
                'name': self._current_entry.display_name,
                'rel': self._current_entry.rel_path,
            },
            workspace_dir=self._summary.workspace_dir,
        )

    def _open_fullscreen_modal(self) -> None:
        dlg = DiffInspectorDialog(
            self._summary,
            initial_rel=self._current_entry.rel_path if self._current_entry else '',
            split_mode=True,
            parent=self.window(),
        )
        dlg.panel.open_file_requested.connect(self.open_file_requested.emit)
        dlg.panel.reveal_file_requested.connect(self.reveal_file_requested.emit)
        dlg.panel.rollback_run_requested.connect(self.rollback_run_requested.emit)
        dlg.panel.refresh_requested.connect(dlg.accept)
        dlg.panel.refresh_requested.connect(self.refresh_requested.emit)
        dlg.panel.more_requested.connect(dlg.accept)
        dlg.panel.more_requested.connect(self.more_requested.emit)
        dlg.exec()
        dlg.deleteLater()
