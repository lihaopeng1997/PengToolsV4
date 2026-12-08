# -*- coding: utf-8 -*-
"""JSON 双栏可视化对比工作区：不一致行/行内高亮、结构化差异表、联动定位与复制报告。"""
from __future__ import annotations

import os
from typing import Callable

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QColor, QFont, QTextCharFormat, QTextCursor, QTextFormat
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QFrame, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QMenu, QPlainTextEdit, QPushButton, QSplitter, QTableWidget,
    QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget,
)

from tools.json_diff import (
    JsonDiffEntry,
    JsonDiffError,
    JsonDiffResult,
    compare_json_texts,
    format_diff_report,
    format_value_preview,
)
from ui.confirm_dialog import show_warning
from ui.design_system import apply_button, apply_list_header, apply_surface, mono_font
from ui.field_metrics import size_line
from ui.file_dialog import get_open_file_name
from ui.foldable_text_edit import FoldablePlainTextEdit
from ui.syntax_highlighters import JsonSyntaxHighlighter

# Prism 晴空棱镜浅色系差异配色（低饱和行底 + 高对比行内与边栏色条）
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


class JsonDiffWidget(QWidget):
    """支持左右双栏对比、高亮差异行与行内字段、点击差异项双栏联动定位的 JSON 对比视图。"""

    def __init__(
        self,
        language: str = 'zh',
        tab_source_provider: Callable[[], list[tuple[str, str]]] | None = None,
        parent=None,
    ):
        super().__init__(parent)
        self.setObjectName('json-diff-widget')
        self.language = language
        self._tab_source_provider = tab_source_provider
        self._result: JsonDiffResult | None = None
        self._filtered_entries: list[JsonDiffEntry] = []
        self._active_entry_idx: int = -1
        self._active_filter: str = 'all'  # 'all' | 'modified' | 'added' | 'removed'
        self._left_source_label: str = ''
        self._right_source_label: str = ''
        self._syncing_scroll = False
        self._setting_text = False
        self._copy_reset_timer = QTimer(self)
        self._copy_reset_timer.setSingleShot(True)
        self._copy_reset_timer.timeout.connect(self._restore_copy_label)
        self._setup_ui()
        self.set_language(language)

    def _setup_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        # 顶栏：对比操作 + 选项 + 差异跳转 + 摘要状态
        toolbar = QFrame()
        apply_surface(toolbar, 'zone')
        toolbar.setObjectName('json-diff-toolbar')
        from ui.wrap_layout import WrapLayout
        bar = WrapLayout(toolbar)
        bar.setContentsMargins(10, 7, 10, 7)
        bar.setSpacing(8)

        self.compare_btn = QPushButton()
        apply_button(self.compare_btn, 'primary', compact=True, icon='refresh', icon_size=14)
        self.compare_btn.clicked.connect(self.run_compare)
        bar.addWidget(self.compare_btn)

        self.swap_btn = QPushButton()
        apply_button(self.swap_btn, 'secondary', compact=True)
        self.swap_btn.clicked.connect(self._swap_sides)
        bar.addWidget(self.swap_btn)

        self.ignore_key_order_cb = QCheckBox()
        self.ignore_key_order_cb.setFixedHeight(28)
        self.ignore_key_order_cb.setChecked(True)
        self.ignore_key_order_cb.toggled.connect(self._recompare_if_ready)
        bar.addWidget(self.ignore_key_order_cb)

        self.ignore_array_order_cb = QCheckBox()
        self.ignore_array_order_cb.setFixedHeight(28)
        self.ignore_array_order_cb.setChecked(False)
        self.ignore_array_order_cb.toggled.connect(self._recompare_if_ready)
        bar.addWidget(self.ignore_array_order_cb)

        self.ignore_type_cb = QCheckBox()
        self.ignore_type_cb.setFixedHeight(28)
        self.ignore_type_cb.setChecked(False)
        self.ignore_type_cb.toggled.connect(self._recompare_if_ready)
        bar.addWidget(self.ignore_type_cb)

        self.sync_scroll_cb = QCheckBox()
        self.sync_scroll_cb.setFixedHeight(28)
        self.sync_scroll_cb.setChecked(True)
        bar.addWidget(self.sync_scroll_cb)

        self.prev_diff_btn = QPushButton()
        apply_button(self.prev_diff_btn, 'ghost', compact=True)
        self.prev_diff_btn.clicked.connect(self.previous_diff)
        bar.addWidget(self.prev_diff_btn)

        self.next_diff_btn = QPushButton()
        apply_button(self.next_diff_btn, 'ghost', compact=True)
        self.next_diff_btn.clicked.connect(self.next_diff)
        bar.addWidget(self.next_diff_btn)

        self.copy_report_btn = QPushButton()
        apply_button(self.copy_report_btn, 'secondary', compact=True, icon='copy', icon_size=14)
        self.copy_report_btn.clicked.connect(self._copy_diff_report)
        bar.addWidget(self.copy_report_btn)

        self.summary_badge = QLabel()
        self.summary_badge.setObjectName('json-diff-badge')
        self.summary_badge.setProperty('diffState', 'idle')
        self.summary_badge.setFixedHeight(28)
        self.summary_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        bar.addWidget(self.summary_badge)

        root.addWidget(toolbar)

        # 上下分隔：上方双栏 JSON 编辑器，下方结构化差异列表
        self.vsplit = QSplitter(Qt.Orientation.Vertical)
        self.vsplit.setChildrenCollapsible(False)
        self.vsplit.setHandleWidth(12)
        self.vsplit.setProperty('prismGutter', True)

        self.hsplit = QSplitter(Qt.Orientation.Horizontal)
        self.hsplit.setChildrenCollapsible(False)
        self.hsplit.setHandleWidth(12)
        self.hsplit.setProperty('prismGutter', True)

        left_card, self.left_title, self.left_from_tab_btn, self.left_paste_btn, self.left_open_btn, self.left_clear_btn, self.left_edit = self._build_side_pane('left')
        right_card, self.right_title, self.right_from_tab_btn, self.right_paste_btn, self.right_open_btn, self.right_clear_btn, self.right_edit = self._build_side_pane('right')
        self._left_highlighter = JsonSyntaxHighlighter(self.left_edit.document())
        self._right_highlighter = JsonSyntaxHighlighter(self.right_edit.document())

        self.hsplit.addWidget(left_card)
        self.hsplit.addWidget(right_card)
        self.hsplit.setSizes([500, 500])
        self.hsplit.setStretchFactor(0, 1)
        self.hsplit.setStretchFactor(1, 1)
        self.vsplit.addWidget(self.hsplit)

        # 联动滚动
        self.left_edit.verticalScrollBar().valueChanged.connect(
            lambda v: self._sync_scrollbar(self.left_edit.verticalScrollBar(), self.right_edit.verticalScrollBar(), v)
        )
        self.right_edit.verticalScrollBar().valueChanged.connect(
            lambda v: self._sync_scrollbar(self.right_edit.verticalScrollBar(), self.left_edit.verticalScrollBar(), v)
        )
        self.left_edit.horizontalScrollBar().valueChanged.connect(
            lambda v: self._sync_scrollbar(self.left_edit.horizontalScrollBar(), self.right_edit.horizontalScrollBar(), v)
        )
        self.right_edit.horizontalScrollBar().valueChanged.connect(
            lambda v: self._sync_scrollbar(self.right_edit.horizontalScrollBar(), self.left_edit.horizontalScrollBar(), v)
        )

        # 下方差异明细区
        diff_card = QFrame()
        apply_surface(diff_card, 'card')
        diff_card.setObjectName('json-diff-list-card')
        diff_layout = QVBoxLayout(diff_card)
        diff_layout.setContentsMargins(10, 8, 10, 8)
        diff_layout.setSpacing(6)

        filter_row = QHBoxLayout()
        filter_row.setSpacing(6)
        self.diff_list_title = QLabel()
        self.diff_list_title.setObjectName('zone-title')
        filter_row.addWidget(self.diff_list_title, 0, Qt.AlignmentFlag.AlignVCenter)

        self.filter_all_btn = QPushButton()
        self.filter_modified_btn = QPushButton()
        self.filter_added_btn = QPushButton()
        self.filter_removed_btn = QPushButton()
        for key, btn in (
            ('all', self.filter_all_btn),
            ('modified', self.filter_modified_btn),
            ('added', self.filter_added_btn),
            ('removed', self.filter_removed_btn),
        ):
            apply_button(btn, 'ghost', compact=True)
            btn.setCheckable(True)
            btn.clicked.connect(lambda _checked=False, k=key: self._set_filter(k))
            filter_row.addWidget(btn, 0, Qt.AlignmentFlag.AlignVCenter)
        self.filter_all_btn.setChecked(True)

        self.diff_search_edit = QLineEdit()
        self.diff_search_edit.setObjectName('json-diff-search')
        self.diff_search_edit.setProperty('compactField', True)
        size_line(self.diff_search_edit, 'search')
        self.diff_search_edit.setClearButtonEnabled(True)
        self.diff_search_edit.textChanged.connect(self._rebuild_diff_table)
        filter_row.addWidget(self.diff_search_edit, 1, Qt.AlignmentFlag.AlignVCenter)
        diff_layout.addLayout(filter_row)

        self.diff_table = QTableWidget(0, 5)
        self.diff_table.setObjectName('json-diff-table')
        self.diff_table.setAlternatingRowColors(False)
        self.diff_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.diff_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.diff_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.diff_table.verticalHeader().hide()
        self.diff_table.setMinimumHeight(130)
        header = self.diff_table.horizontalHeader()
        try:
            apply_list_header(header)
        except Exception:
            pass
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self.diff_table.setColumnWidth(1, 220)
        self.diff_table.currentCellChanged.connect(self._on_diff_row_selected)
        self.diff_table.cellClicked.connect(lambda r, _c: self._focus_diff_row(r))
        self.diff_table.cellDoubleClicked.connect(self._on_diff_row_double_clicked)
        self.diff_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.diff_table.customContextMenuRequested.connect(self._show_diff_context_menu)
        diff_layout.addWidget(self.diff_table, 1)

        self.vsplit.addWidget(diff_card)
        self.vsplit.setSizes([420, 210])
        self.vsplit.setStretchFactor(0, 65)
        self.vsplit.setStretchFactor(1, 35)
        root.addWidget(self.vsplit, 1)

    def _build_side_pane(self, side: str):
        card = QFrame()
        apply_surface(card, 'card')
        card.setObjectName(f'json-diff-{side}-card')
        layout = QVBoxLayout(card)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(6)

        head = QHBoxLayout()
        head.setSpacing(6)
        title = QLabel()
        title.setObjectName('zone-title')
        head.addWidget(title, 1, Qt.AlignmentFlag.AlignVCenter)

        from_tab_btn = QPushButton()
        apply_button(from_tab_btn, 'ghost', compact=True)
        from_tab_btn.setProperty('menuButton', True)
        menu = QMenu(from_tab_btn)
        menu.aboutToShow.connect(lambda m=menu, s=side: self._populate_tab_source_menu(m, s))
        from_tab_btn.setMenu(menu)
        head.addWidget(from_tab_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        paste_btn = QPushButton()
        apply_button(paste_btn, 'ghost', compact=True)
        paste_btn.setMinimumWidth(48)
        paste_btn.clicked.connect(lambda: self._paste_side(side))
        head.addWidget(paste_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        open_btn = QPushButton()
        apply_button(open_btn, 'ghost', compact=True)
        open_btn.setMinimumWidth(48)
        open_btn.clicked.connect(lambda: self._open_side_file(side))
        head.addWidget(open_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        clear_btn = QPushButton()
        apply_button(clear_btn, 'ghost', compact=True)
        clear_btn.setMinimumWidth(48)
        clear_btn.clicked.connect(lambda: self._clear_side(side))
        head.addWidget(clear_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(head)

        edit = FoldablePlainTextEdit(fold_mode='auto', glance=False, show_line_numbers=True)
        edit.setObjectName('json-text')
        edit.setFont(mono_font())
        edit.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        edit.set_indent_guide_step(2)
        edit.textChanged.connect(lambda s=side: self._on_side_edited(s))
        layout.addWidget(edit, 1)

        return card, title, from_tab_btn, paste_btn, open_btn, clear_btn, edit

    def _populate_tab_source_menu(self, menu: QMenu, side: str):
        menu.clear()
        zh = self.language == 'zh'
        sources = self._tab_source_provider() if callable(self._tab_source_provider) else []
        if not sources:
            empty = menu.addAction('暂无可载入的 JSON 标签' if zh else 'No JSON tabs available')
            empty.setEnabled(False)
            return
        for tab_title, text in sources:
            has_content = bool((text or '').strip())
            label = tab_title if has_content else f'{tab_title}（空）' if zh else f'{tab_title} (empty)'
            act = menu.addAction(label)
            act.setEnabled(has_content)
            act.triggered.connect(lambda _checked=False, s=side, t=text, lbl=tab_title: self._load_into_side(s, t, lbl))

    def _load_into_side(self, side: str, text: str, source_label: str = ''):
        if side == 'left':
            self.set_left_text(text, source_label=source_label, auto_compare=bool(self.right_edit.toPlainText().strip()))
        else:
            self.set_right_text(text, source_label=source_label, auto_compare=bool(self.left_edit.toPlainText().strip()))

    def _paste_side(self, side: str):
        text = QApplication.clipboard().text()
        if text:
            self._load_into_side(side, text, '剪贴板' if self.language == 'zh' else 'Clipboard')

    def _open_side_file(self, side: str):
        zh = self.language == 'zh'
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        start = get_dialog_start_dir('format_json_open')
        path, _ = get_open_file_name(
            self,
            '打开 JSON 文件' if zh else 'Open JSON file',
            start,
            'JSON (*.json *.txt);;All (*.*)',
            language=self.language,
        )
        if not path:
            return
        remember_dialog_path('format_json_open', path)
        try:
            self._load_into_side(side, _read_text_file(path), os.path.basename(path))
        except OSError as exc:
            show_warning(self, 'JSON 对比' if zh else 'JSON Diff', str(exc))

    def _clear_side(self, side: str):
        target = self.left_edit if side == 'left' else self.right_edit
        target.clear()
        if side == 'left':
            self._left_source_label = ''
        else:
            self._right_source_label = ''
        self._refresh_side_titles()
        self._clear_highlights()

    def _on_side_edited(self, _side: str):
        if self._setting_text:
            return
        # 编辑后清掉旧的过期高亮，避免行号错位误导
        if self._result is not None:
            self._clear_highlights(keep_table=False)

    def _sync_scrollbar(self, src_bar, dst_bar, value: int):
        if self._syncing_scroll or not self.sync_scroll_cb.isChecked():
            return
        self._syncing_scroll = True
        try:
            dst_bar.setValue(min(dst_bar.maximum(), max(dst_bar.minimum(), value)))
        finally:
            self._syncing_scroll = False

    def set_language(self, language: str):
        self.language = language
        zh = language == 'zh'
        self.compare_btn.setText('格式化并对比' if zh else 'Format & Diff')
        self.swap_btn.setText('互换左右' if zh else 'Swap')
        self.ignore_key_order_cb.setText('忽略键顺序' if zh else 'Ignore key order')
        self.ignore_array_order_cb.setText('忽略数组顺序' if zh else 'Ignore array order')
        self.ignore_type_cb.setText('忽略类型差异' if zh else 'Loose types')
        self.ignore_type_cb.setToolTip(
            '勾选后将 "100" 与 100、"true" 与 true 视为一致'
            if zh else
            'Treat "100" == 100 and "true" == true as equal'
        )
        self.sync_scroll_cb.setText('同步滚动' if zh else 'Sync scroll')
        self.prev_diff_btn.setText('上一处 ↑' if zh else 'Prev ↑')
        self.next_diff_btn.setText('下一处 ↓' if zh else 'Next ↓')
        self._restore_copy_label()

        self._refresh_side_titles()
        for btn in (self.left_from_tab_btn, self.right_from_tab_btn):
            btn.setText('从标签载入' if zh else 'From tab')
        for btn in (self.left_paste_btn, self.right_paste_btn):
            btn.setText('粘贴' if zh else 'Paste')
        for btn in (self.left_open_btn, self.right_open_btn):
            btn.setText('打开' if zh else 'Open')
        for btn in (self.left_clear_btn, self.right_clear_btn):
            btn.setText('清空' if zh else 'Clear')

        self.left_edit.setPlaceholderText(
            '在此粘贴或从已有 JSON 标签载入基准 JSON…' if zh else 'Paste or load base JSON…'
        )
        self.right_edit.setPlaceholderText(
            '在此粘贴或从已有 JSON 标签载入对比 JSON…' if zh else 'Paste or load target JSON…'
        )
        self.diff_list_title.setText('差异明细' if zh else 'Differences')
        self.diff_search_edit.setPlaceholderText(
            '按 JSONPath 或值过滤差异…' if zh else 'Filter diffs by JSONPath or value…'
        )
        self.diff_table.setHorizontalHeaderLabels(
            ['差异类型', 'JSONPath', '左侧值', '右侧值', '行号']
            if zh else
            ['Type', 'JSONPath', 'Left Value', 'Right Value', 'Lines']
        )
        self._update_filter_buttons()
        self._update_summary_badge()

    def _refresh_side_titles(self):
        zh = self.language == 'zh'
        base_l = '左侧 JSON（基准）' if zh else 'Left JSON (Base)'
        base_r = '右侧 JSON（对比）' if zh else 'Right JSON (Target)'
        self.left_title.setText(f'{base_l} · {self._left_source_label}' if self._left_source_label else base_l)
        self.right_title.setText(f'{base_r} · {self._right_source_label}' if self._right_source_label else base_r)

    def _restore_copy_label(self):
        self.copy_report_btn.setText('复制差异摘要' if self.language == 'zh' else 'Copy report')

    def set_left_text(self, text: str, *, source_label: str = '', auto_compare: bool = False):
        self._left_source_label = (source_label or '').strip()
        self._refresh_side_titles()
        self._setting_text = True
        try:
            self.left_edit.setPlainText(text or '')
        finally:
            self._setting_text = False
        if auto_compare and (self.left_edit.toPlainText().strip() and self.right_edit.toPlainText().strip()):
            self.run_compare()

    def set_right_text(self, text: str, *, source_label: str = '', auto_compare: bool = False):
        self._right_source_label = (source_label or '').strip()
        self._refresh_side_titles()
        self._setting_text = True
        try:
            self.right_edit.setPlainText(text or '')
        finally:
            self._setting_text = False
        if auto_compare and (self.left_edit.toPlainText().strip() and self.right_edit.toPlainText().strip()):
            self.run_compare()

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

    def run_compare(self) -> bool:
        zh = self.language == 'zh'
        left_raw = self.left_edit.toPlainText()
        right_raw = self.right_edit.toPlainText()
        if not left_raw.strip() or not right_raw.strip():
            self._clear_highlights()
            self._set_badge(
                '请先在左右两侧都填入 JSON 内容' if zh else 'Provide JSON on both sides first',
                'idle',
            )
            return False

        try:
            result = compare_json_texts(
                left_raw,
                right_raw,
                ignore_key_order=self.ignore_key_order_cb.isChecked(),
                ignore_array_order=self.ignore_array_order_cb.isChecked(),
                ignore_type_diff=self.ignore_type_cb.isChecked(),
            )
        except JsonDiffError as exc:
            self._clear_highlights()
            self._set_badge(str(exc), 'error')
            show_warning(self, 'JSON 对比' if zh else 'JSON Diff', str(exc))
            return False

        self._result = result
        self._setting_text = True
        try:
            self.left_edit.setPlainText(result.left_formatted)
            self.right_edit.setPlainText(result.right_formatted)
        finally:
            self._setting_text = False

        self._active_entry_idx = -1
        self._apply_editor_highlights(active_entry=None)
        self._update_filter_buttons()
        self._rebuild_diff_table()
        self._update_summary_badge()
        if self._filtered_entries:
            self._focus_diff_row(0)
        return True

    def _apply_editor_highlights(self, *, active_entry: JsonDiffEntry | None):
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

    def _set_filter(self, key: str):
        self._active_filter = key
        for k, btn in (
            ('all', self.filter_all_btn),
            ('modified', self.filter_modified_btn),
            ('added', self.filter_added_btn),
            ('removed', self.filter_removed_btn),
        ):
            btn.setChecked(k == key)
        self._rebuild_diff_table()

    def _update_filter_buttons(self):
        zh = self.language == 'zh'
        counts = self._result.counts() if self._result is not None else {'total': 0, 'modified': 0, 'added': 0, 'removed': 0}
        self.filter_all_btn.setText(f"全部 ({counts['total']})" if zh else f"All ({counts['total']})")
        self.filter_modified_btn.setText(f"不一致 ({counts['modified']})" if zh else f"Changed ({counts['modified']})")
        self.filter_added_btn.setText(f"仅右侧新增 ({counts['added']})" if zh else f"Added ({counts['added']})")
        self.filter_removed_btn.setText(f"仅左侧删除 ({counts['removed']})" if zh else f"Removed ({counts['removed']})")

    def _set_badge(self, text: str, state: str):
        self.summary_badge.setText(text)
        self.summary_badge.setProperty('diffState', state)
        style = self.summary_badge.style()
        if style is not None:
            style.unpolish(self.summary_badge)
            style.polish(self.summary_badge)

    def _update_summary_badge(self):
        zh = self.language == 'zh'
        if self._result is None:
            self._set_badge('粘贴两份 JSON 后点击「格式化并对比」' if zh else 'Paste two JSONs and click Diff', 'idle')
            return
        if self._result.is_equal:
            self._set_badge('✓ 完全一致（0 处差异）' if zh else '✓ Identical (0 diffs)', 'equal')
            return
        c = self._result.counts()
        pos = f'{self._active_entry_idx + 1}/{len(self._filtered_entries)} · ' if (self._filtered_entries and self._active_entry_idx >= 0) else ''
        self._set_badge(
            f"{pos}共 {c['total']} 处差异：不一致 {c['modified']} · 新增 {c['added']} · 删除 {c['removed']}"
            if zh else
            f"{pos}{c['total']} diff(s): {c['modified']} changed · {c['added']} added · {c['removed']} removed",
            'diff',
        )

    def _rebuild_diff_table(self):
        zh = self.language == 'zh'
        entries = list(self._result.entries) if self._result is not None else []
        if self._active_filter == 'modified':
            entries = [e for e in entries if e.kind in ('changed', 'type_changed')]
        elif self._active_filter == 'added':
            entries = [e for e in entries if e.kind == 'added']
        elif self._active_filter == 'removed':
            entries = [e for e in entries if e.kind == 'removed']

        needle = (self.diff_search_edit.text() or '').strip().casefold()
        if needle:
            entries = [
                e for e in entries
                if needle in e.path.casefold()
                or needle in format_value_preview(e.left_value, 400).casefold()
                or needle in format_value_preview(e.right_value, 400).casefold()
            ]

        self._filtered_entries = entries
        self._active_entry_idx = -1

        kind_meta = {
            'changed': ('值不一致' if zh else 'Changed', QColor('#B45309'), QColor('#FEF6DF')),
            'type_changed': ('类型不同' if zh else 'Type diff', QColor('#6D28D9'), QColor('#F3ECFF')),
            'added': ('仅右侧新增' if zh else 'Added', QColor('#047857'), QColor('#E9F9EF')),
            'removed': ('仅左侧删除' if zh else 'Removed', QColor('#BE123C'), QColor('#FDECEC')),
        }

        self.diff_table.setUpdatesEnabled(False)
        try:
            self.diff_table.setRowCount(len(entries))
            mono = mono_font()
            for row, entry in enumerate(entries):
                label, fg, bg = kind_meta.get(entry.kind, (entry.kind, QColor('#334155'), QColor('#FFFFFF')))
                left_str = '—' if entry.kind == 'added' else format_value_preview(entry.left_value, 140)
                right_str = '—' if entry.kind == 'removed' else format_value_preview(entry.right_value, 140)
                if entry.kind == 'type_changed':
                    left_str = f'[{entry.left_type}] {left_str}'
                    right_str = f'[{entry.right_type}] {right_str}'
                line_str = f'L{entry.left_line} ↔ R{entry.right_line}'

                cells = (
                    QTableWidgetItem(label),
                    QTableWidgetItem(entry.path),
                    QTableWidgetItem(left_str),
                    QTableWidgetItem(right_str),
                    QTableWidgetItem(line_str),
                )
                bold_font = cells[0].font()
                bold_font.setBold(True)
                cells[0].setFont(bold_font)
                cells[0].setForeground(fg)
                cells[1].setFont(mono)
                cells[2].setFont(mono)
                cells[3].setFont(mono)
                cells[1].setToolTip(entry.path)
                cells[2].setToolTip(format_value_preview(entry.left_value, 1000) if entry.kind != 'added' else '')
                cells[3].setToolTip(format_value_preview(entry.right_value, 1000) if entry.kind != 'removed' else '')
                for col, item in enumerate(cells):
                    item.setBackground(bg)
                    self.diff_table.setItem(row, col, item)
        finally:
            self.diff_table.setUpdatesEnabled(True)

        self._update_summary_badge()

    def _on_diff_row_selected(self, row: int, _col: int, _prev_row: int, _prev_col: int):
        if row >= 0:
            self._focus_diff_row(row)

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

    def next_diff(self):
        if not self._filtered_entries:
            return
        nxt = (self._active_entry_idx + 1) % len(self._filtered_entries)
        self._focus_diff_row(nxt)

    def previous_diff(self):
        if not self._filtered_entries:
            return
        prv = (self._active_entry_idx - 1) % len(self._filtered_entries)
        self._focus_diff_row(prv)

    def _on_diff_row_double_clicked(self, row: int, _col: int):
        if 0 <= row < len(self._filtered_entries):
            QApplication.clipboard().setText(self._filtered_entries[row].path)

    def _show_diff_context_menu(self, pos):
        row = self.diff_table.rowAt(pos.y())
        if row < 0 or row >= len(self._filtered_entries):
            return
        entry = self._filtered_entries[row]
        zh = self.language == 'zh'
        menu = QMenu(self)
        act_path = menu.addAction('复制 JSONPath' if zh else 'Copy JSONPath')
        act_left = menu.addAction('复制左侧值' if zh else 'Copy left value')
        act_right = menu.addAction('复制右侧值' if zh else 'Copy right value')
        act_left.setEnabled(entry.kind != 'added')
        act_right.setEnabled(entry.kind != 'removed')
        chosen = menu.exec(self.diff_table.viewport().mapToGlobal(pos))
        if chosen is act_path:
            QApplication.clipboard().setText(entry.path)
        elif chosen is act_left:
            QApplication.clipboard().setText(format_value_preview(entry.left_value, 100000))
        elif chosen is act_right:
            QApplication.clipboard().setText(format_value_preview(entry.right_value, 100000))

    def _copy_diff_report(self):
        if self._result is None:
            return
        report = format_diff_report(self._result, language=self.language)
        QApplication.clipboard().setText(report)
        self.copy_report_btn.setText('已复制' if self.language == 'zh' else 'Copied')
        self._copy_reset_timer.start(1600)
