# -*- coding: utf-8 -*-
"""自我学习工作台（搜索、工作簿/CSV 表格工作台、Word 与文档阅读/编辑）。"""

from __future__ import annotations

import copy
import datetime
import os
import sys

from PyQt6.QtCore import QEvent, QPoint, Qt, QThread, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QCursor, QDesktopServices, QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QComboBox, QDialog, QDialogButtonBox,
    QFormLayout, QFrame, QHBoxLayout, QHeaderView, QInputDialog, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QMenu, QPlainTextEdit,
    QPushButton, QSizePolicy, QSplitter, QStackedWidget, QTabBar,
    QTableView, QTableWidget, QTableWidgetItem, QTextEdit, QToolTip,
    QVBoxLayout, QWidget,
)

from tools.personal_knowledge import (
    CATEGORIES,
    SENSITIVE_PATTERN,
    WORKBOOK_MASK,
    entry_fingerprint,
    export_word_entry,
    export_workbook_entry,
    extract_document_entries,
    extract_workbook_entries,
    group_knowledge_results,
    load_custom_entries,
    load_seed_entries,
    masked_workbook_rows,
    merge_knowledge_entries,
    organize_content,
    plaintext_workbook_rows,
    rebuild_search_index,
    remove_entry_index,
    save_custom_entries,
    search_entries_detailed,
    update_entry_index,
    workbook_display_name,
    workbook_group,
    workbook_header_row_index,
    workbook_visible_row_indexes,
)
from ui.confirm_dialog import confirm_action, show_info, show_success, show_warning
from ui.design_system import apply_button
from ui.dialog_buttons import clamp_dialog_geometry, localize_button_box
from ui.field_metrics import apply_form, size_combo, size_compact_button, size_line
from ui.file_dialog import get_open_file_name, get_open_file_names, get_save_file_name
from ui.motion import play_dialog_enter
from ui.splitter_prefs import install_splitter_prefs
from ui.table_utils import autofit_columns


class PasteKnowledgeDialog(QDialog):
    def __init__(self, initial_text='', parent=None):
        super().__init__(parent)
        self.setWindowTitle('粘贴后自动整理')
        clamp_dialog_geometry(self, 640, 500, min_width=540, min_height=380)
        layout = QVBoxLayout(self)
        note = QLabel('整篇直接粘贴即可。软件会自动切段、生成标题、判断分类并批量保存。')
        note.setObjectName('ops-safety-note')
        note.setWordWrap(True)
        layout.addWidget(note)
        self.content_edit = QPlainTextEdit(initial_text)
        self.content_edit.setPlaceholderText('把杂乱笔记、连接信息、操作说明或学习内容全部粘贴到这里……')
        layout.addWidget(self.content_edit, 1)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        localize_button_box(buttons, 'zh', Save='自动整理并保存')
        buttons.accepted.connect(self._accept_checked)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def showEvent(self, event):
        super().showEvent(event)
        play_dialog_enter(self)

    def _accept_checked(self):
        if not self.content_edit.toPlainText().strip():
            show_warning(self, 'PengTools 私人版', '请先粘贴内容。')
            return
        self.accept()

    def text(self):
        return self.content_edit.toPlainText()


class KnowledgeEditDialog(QDialog):
    def __init__(self, entry=None, parent=None, *, meta_only: bool = False):
        super().__init__(parent)
        self._meta_only = bool(meta_only)
        self.setWindowTitle(
            '编辑资料信息' if self._meta_only else ('编辑学习内容' if entry else '新增学习内容')
        )
        clamp_dialog_geometry(
            self,
            640 if not self._meta_only else 520,
            520 if not self._meta_only else 240,
            min_width=460,
            min_height=210 if self._meta_only else 400,
        )
        layout = QVBoxLayout(self)
        form = QFormLayout()
        apply_form(form)
        self.title_edit = QLineEdit(entry.get('title', '') if entry else '')
        size_line(self.title_edit, 'std')
        self.category_combo = QComboBox()
        size_combo(self.category_combo, 'md')
        for key, label in CATEGORIES.items():
            if key != 'all':
                self.category_combo.addItem(label, key)
        if entry:
            self.category_combo.setCurrentIndex(max(0, self.category_combo.findData(entry.get('category'))))
        self.tags_edit = QLineEdit(entry.get('tags', '') if entry else '')
        size_line(self.tags_edit, 'std')
        form.addRow('标题', self.title_edit)
        form.addRow('分类', self.category_combo)
        form.addRow('标签', self.tags_edit)
        layout.addLayout(form)
        self.content_edit = QPlainTextEdit(entry.get('content', '') if entry else '')
        self.content_edit.setPlaceholderText('记录知识、操作步骤、问题处理过程或任意学习内容……')
        if self._meta_only:
            self.content_edit.hide()
        else:
            layout.addWidget(self.content_edit, 1)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        localize_button_box(buttons, 'zh')
        buttons.accepted.connect(self._accept_checked)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def showEvent(self, event):
        super().showEvent(event)
        play_dialog_enter(self)

    def _accept_checked(self):
        if not self.title_edit.text().strip():
            show_warning(self, 'PengTools 私人版', '标题不能为空。')
            return
        if not self._meta_only and not self.content_edit.toPlainText().strip():
            show_warning(self, 'PengTools 私人版', '标题和内容不能为空。')
            return
        self.accept()

    def values(self):
        data = {
            'title': self.title_edit.text().strip(),
            'category': self.category_combo.currentData(),
            'tags': self.tags_edit.text().strip(),
        }
        if not self._meta_only:
            data['content'] = self.content_edit.toPlainText().strip()
        return data


class _WorkbookTable(QTableWidget):
    """类 Excel 表格视图：支持单格/区域框选、Ctrl+C 复制选区、F2 编辑、可选首列冻结与自动换行。"""

    copy_selection_requested = pyqtSignal()
    edit_cell_requested = pyqtSignal()
    frozen_context_requested = pyqtSignal(QPoint)

    def __init__(self):
        super().__init__()
        self._freeze_enabled = False
        self._auto_wrap = False

        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectItems)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setAlternatingRowColors(True)
        self.setWordWrap(False)
        self.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.verticalHeader().setDefaultSectionSize(30)
        self.verticalHeader().setMinimumSectionSize(24)
        self.verticalHeader().setSectionsClickable(True)
        self.verticalHeader().sectionClicked.connect(self._on_row_header_clicked)

        self.frozen = QTableView(self)
        self.frozen.setModel(self.model())
        self.frozen.setSelectionModel(self.selectionModel())
        self.frozen.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.frozen.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.frozen.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectItems)
        self.frozen.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.frozen.setAlternatingRowColors(True)
        self.frozen.setWordWrap(False)
        self.frozen.setFrameShape(QFrame.Shape.NoFrame)
        self.frozen.verticalHeader().hide()
        self.frozen.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.frozen.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.frozen.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.frozen.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.frozen.customContextMenuRequested.connect(self._on_frozen_context_menu)
        self.frozen.doubleClicked.connect(lambda index: self.cellDoubleClicked.emit(index.row(), index.column()))
        self.frozen.horizontalHeader().setSectionsClickable(True)
        self.frozen.horizontalHeader().sectionClicked.connect(self.horizontalHeader().sectionClicked.emit)
        self.frozen.horizontalHeader().sectionDoubleClicked.connect(self.horizontalHeader().sectionDoubleClicked.emit)
        self.frozen.horizontalHeader().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.frozen.horizontalHeader().customContextMenuRequested.connect(
            lambda pos: self.horizontalHeader().customContextMenuRequested.emit(pos)
        )
        self.frozen.horizontalHeader().sectionResized.connect(self._sync_first_column_width)

        self.horizontalScrollBar().valueChanged.connect(self.sync_frozen_geometry)
        self.verticalScrollBar().valueChanged.connect(self.frozen.verticalScrollBar().setValue)
        self.frozen.verticalScrollBar().valueChanged.connect(self.verticalScrollBar().setValue)
        self.horizontalHeader().sectionResized.connect(self.sync_frozen_geometry)
        self.horizontalHeader().geometriesChanged.connect(self.sync_frozen_geometry)
        self.verticalHeader().sectionResized.connect(self._sync_row_height)
        self.viewport().stackUnder(self.frozen)
        self.frozen.hide()

    def _on_row_header_clicked(self, logical_row: int):
        if 0 <= logical_row < self.rowCount():
            self.selectRow(logical_row)
            if self.columnCount() > 0:
                first_col = next((c for c in range(self.columnCount()) if not self.isColumnHidden(c)), 0)
                self.setCurrentCell(logical_row, first_col)

    def _on_frozen_context_menu(self, pos: QPoint):
        global_pt = self.frozen.viewport().mapToGlobal(pos)
        local_pt = self.viewport().mapFromGlobal(global_pt)
        self.frozen_context_requested.emit(local_pt)

    def set_freeze_first_column(self, enabled: bool):
        self._freeze_enabled = bool(enabled)
        self.sync_frozen_geometry()

    def is_freeze_first_column(self) -> bool:
        return self._freeze_enabled

    def set_auto_wrap(self, enabled: bool):
        self._auto_wrap = bool(enabled)
        self.setWordWrap(self._auto_wrap)
        self.frozen.setWordWrap(self._auto_wrap)
        elide = Qt.TextElideMode.ElideNone if self._auto_wrap else Qt.TextElideMode.ElideRight
        self.setTextElideMode(elide)
        self.frozen.setTextElideMode(elide)
        self.apply_row_heights()

    def apply_row_heights(self):
        if self._auto_wrap:
            self.resizeRowsToContents()
            for r in range(self.rowCount()):
                h = max(28, min(160, self.rowHeight(r) + 6))
                self.setRowHeight(r, h)
                self.frozen.setRowHeight(r, h)
        else:
            for r in range(self.rowCount()):
                self.setRowHeight(r, 30)
                self.frozen.setRowHeight(r, 30)

    def _sync_first_column_width(self, column, _old, width):
        if column == 0 and width > 0 and not self.isColumnHidden(0) and width != self.columnWidth(0):
            self.setColumnWidth(0, width)

    def _sync_row_height(self, row, _old, height):
        self.frozen.setRowHidden(row, self.isRowHidden(row))
        if height:
            self.frozen.setRowHeight(row, height)

    def sync_frozen_geometry(self, *_args):
        scrolled = self.horizontalScrollBar().value() > 0
        enabled = bool(
            self._freeze_enabled
            and self.columnCount() > 1
            and not self.isColumnHidden(0)
            and scrolled
        )
        self.frozen.setVisible(enabled)
        if enabled:
            rect = self.viewport().geometry()
            header_h = self.horizontalHeader().height()
            col0_w = min(max(40, self.columnWidth(0)), max(40, int(rect.width() * 0.45)))
            self.frozen.horizontalHeader().setVisible(True)
            self.frozen.horizontalHeader().setFixedHeight(header_h)
            self.frozen.setColumnWidth(0, col0_w)
            self.frozen.setGeometry(rect.x(), rect.y() - header_h, col0_w, rect.height() + header_h)
            self.frozen.raise_()

    def keyPressEvent(self, event):  # noqa: N802
        if event.matches(QKeySequence.StandardKey.Copy):
            self.copy_selection_requested.emit()
            event.accept()
            return
        if event.key() == Qt.Key.Key_F2:
            self.edit_cell_requested.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def resizeEvent(self, event):  # noqa: N802
        super().resizeEvent(event)
        self.sync_frozen_geometry()


class KnowledgeTab(QWidget):
    _WORKBOOK_PAGE_SIZE = 1000
    _ROLE_GROUP = int(Qt.ItemDataRole.UserRole) + 1

    def __init__(self, language='zh'):
        super().__init__()
        self.language = language
        self._seed_entries = load_seed_entries()
        self._custom_entries = load_custom_entries()
        self._filtered: list[dict] = []
        self._detailed_hits: list[dict] = []
        self._grouped_items: list[dict] = []
        self._current: dict | None = None
        self._current_group: dict | None = None
        self._hidden_rows: dict[str, set[int]] = {}
        self._hidden_columns: dict[str, set[int]] = {}
        self._highlighted_cells: list[tuple[QTableWidgetItem, QBrush]] = []
        self._all_workbook_rows: list[list[str]] = []
        self._filtered_source_rows: list[int] = []
        self._workbook_rows: list[list[str]] = []
        self._workbook_row_map: list[int] = []
        self._workbook_page: int = 0
        self._workbook_entry_id: str | None = None
        self._sheet_entries: list[dict] = []
        self._sheet_hit_counts: dict[str, int] = {}
        self._sort_by_sheet: dict[str, tuple[int, int]] = {}  # sheet_id -> (col, 1 asc / -1 desc)
        self._column_filter_rules: list[tuple[int, str, str]] = []
        self._formula_multiline: bool = False
        self._formula_dirty: bool = False
        self._formula_cell: tuple[int, int] | None = None  # (src_row, col)
        self._selected_header_col: int | None = None
        self._word_editing: bool = False
        # In-document match navigation state
        self._find_local_override: bool = False
        self._find_text_spans: list[tuple[int, int]] = []
        self._find_table_matches: list[tuple[int, int]] = []  # (filtered_idx, col)
        self._find_index: int = 0

        rebuild_search_index(self.all_entries())
        self._setup_ui()
        self._install_shortcuts()
        self.set_language(language)
        self._refresh()

    def _setup_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)

        # Top global actions (compact 1-row bar)
        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(8)
        actions.addStretch(1)
        self.paste_btn = QPushButton('直接粘贴整理')
        apply_button(self.paste_btn, 'secondary', compact=True)
        self.paste_btn.clicked.connect(self._paste_content)
        actions.addWidget(self.paste_btn)
        self.import_btn = QPushButton('导入文档')
        apply_button(self.import_btn, 'primary', compact=True)
        self.import_btn.clicked.connect(self._import_documents)
        actions.addWidget(self.import_btn)
        self.add_btn = QPushButton('新增一条')
        apply_button(self.add_btn, 'secondary', compact=True)
        self.add_btn.clicked.connect(self._add_entry)
        actions.addWidget(self.add_btn)
        root.addLayout(actions)

        self.note = QLabel()
        self.note.setObjectName('ops-safety-note')
        self.note.setWordWrap(True)
        self.note.hide()
        root.addWidget(self.note)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setHandleWidth(12)
        splitter.setProperty('prismGutter', True)
        self.learn_splitter = splitter
        splitter.setChildrenCollapsible(False)

        # ── Left Rail ────────────────────────────────────────────────────
        left = QFrame()
        left.setObjectName('ops-list-card')
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(10, 10, 10, 10)
        left_layout.setSpacing(8)

        self.search_edit = QLineEdit()
        self.search_edit.setObjectName('learn-search')
        size_line(self.search_edit, 'search')
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setMinimumWidth(0)
        self.search_edit.setFixedHeight(32)
        self.search_edit.textChanged.connect(self._on_search_changed)
        self.search_edit.returnPressed.connect(self._do_search)
        self._search_debounce = QTimer(self)
        self._search_debounce.setSingleShot(True)
        self._search_debounce.setInterval(180)
        self._search_debounce.timeout.connect(self._do_search)
        left_layout.addWidget(self.search_edit)

        self.category_combo = QComboBox()
        size_combo(self.category_combo, 'md')
        for key, label in CATEGORIES.items():
            self.category_combo.addItem(label, key)
        self.category_combo.currentIndexChanged.connect(self._on_category_changed)
        self.category_combo.setMinimumWidth(0)
        left_layout.addWidget(self.category_combo)

        count_row = QHBoxLayout()
        self.list_title = QLabel('资料库')
        self.list_title.setObjectName('zone-title')
        count_row.addWidget(self.list_title)
        count_row.addStretch()
        self.result_count = QLabel()
        self.result_count.setObjectName('small-label')
        count_row.addWidget(self.result_count)
        left_layout.addLayout(count_row)

        self.entry_list = QListWidget()
        self.entry_list.setObjectName('ops-command-list')
        self.entry_list.setWordWrap(True)
        self.entry_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.entry_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.entry_list.customContextMenuRequested.connect(self._show_entry_menu)
        self.entry_list.currentItemChanged.connect(self._show_entry)
        self.entry_list.itemDoubleClicked.connect(self._on_entry_double_clicked)
        left_layout.addWidget(self.entry_list, 1)
        splitter.addWidget(left)

        # ── Right Detail Panel ───────────────────────────────────────────
        right = QWidget()
        detail = QVBoxLayout(right)
        detail.setContentsMargins(0, 0, 0, 0)
        detail.setSpacing(8)

        # Row 1: Consolidated Header + Action Bar (replaces old title + meta + bottom action_row)
        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(10)

        header_left = QVBoxLayout()
        header_left.setContentsMargins(0, 0, 0, 0)
        header_left.setSpacing(2)
        title_line = QHBoxLayout()
        title_line.setContentsMargins(0, 0, 0, 0)
        title_line.setSpacing(8)
        self.title_label = QLabel('请选择内容')
        self.title_label.setObjectName('ops-title')
        self.title_label.setWordWrap(False)
        self.title_label.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        title_line.addWidget(self.title_label, 0, Qt.AlignmentFlag.AlignVCenter)
        self.category_badge = QLabel()
        self.category_badge.setObjectName('learn-category-badge')
        self.category_badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        title_line.addWidget(self.category_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        self.sensitive_badge = QLabel('含访问资料')
        self.sensitive_badge.setObjectName('private-sensitive-badge')
        self.sensitive_badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        title_line.addWidget(self.sensitive_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        title_line.addStretch(1)
        header_left.addLayout(title_line)

        self.meta_label = QLabel()
        self.meta_label.setObjectName('small-label')
        header_left.addWidget(self.meta_label)
        header_row.addLayout(header_left, 1)

        header_actions = QHBoxLayout()
        header_actions.setContentsMargins(0, 0, 0, 0)
        header_actions.setSpacing(6)
        header_actions.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        self.sync_source_btn = QPushButton('同步原文件')
        apply_button(self.sync_source_btn, 'secondary', compact=True)
        self.sync_source_btn.setToolTip('从原本地文件一键重新同步最新内容')
        self.sync_source_btn.clicked.connect(self._sync_from_source)
        self.sync_source_btn.hide()
        header_actions.addWidget(self.sync_source_btn)

        self.open_source_btn = QPushButton('打开原文件')
        apply_button(self.open_source_btn, 'ghost', compact=True)
        self.open_source_btn.setToolTip('使用本机默认程序（Excel/Word 等）打开原文件')
        self.open_source_btn.clicked.connect(self._open_source_file)
        self.open_source_btn.hide()
        header_actions.addWidget(self.open_source_btn)

        self.edit_btn = QPushButton('编辑')
        apply_button(self.edit_btn, 'secondary', compact=True)
        self.edit_btn.clicked.connect(self._edit_entry)
        header_actions.addWidget(self.edit_btn)

        self.copy_btn = QPushButton('复制内容')
        apply_button(self.copy_btn, 'secondary', compact=True)
        self.copy_btn.clicked.connect(self._copy_entry)
        header_actions.addWidget(self.copy_btn)

        self.export_menu_btn = QPushButton('导出')
        apply_button(self.export_menu_btn, 'secondary', compact=True)
        self._export_menu = QMenu(self.export_menu_btn)
        self.export_visible_btn = self._export_menu.addAction('导出当前筛选结果 (.xlsx)', lambda: self._export_table(True))
        self.export_all_btn = self._export_menu.addAction('导出整张工作表 (.xlsx)', lambda: self._export_table(False))
        self.export_menu_btn.setMenu(self._export_menu)
        header_actions.addWidget(self.export_menu_btn)

        self.update_btn = QPushButton('更新文件')
        apply_button(self.update_btn, 'secondary', compact=True)
        self.update_btn.clicked.connect(self._update_entry_file)
        header_actions.addWidget(self.update_btn)

        self.more_entry_btn = QPushButton('更多')
        apply_button(self.more_entry_btn, 'ghost', compact=True)
        self._more_entry_menu = QMenu(self.more_entry_btn)
        self.more_entry_btn.setMenu(self._more_entry_menu)
        header_actions.addWidget(self.more_entry_btn)

        # Hidden alias for callers/tests referencing delete_btn directly
        self.delete_btn = QPushButton('删除')
        apply_button(self.delete_btn, 'danger', compact=True)
        self.delete_btn.clicked.connect(self._delete_entry)
        self.delete_btn.hide()

        header_row.addLayout(header_actions)
        detail.addLayout(header_row)

        # Row 2 (Conditional): In-Document Match Navigator Bar (Ctrl+F / F3 / Shift+F3)
        self.find_bar = QFrame()
        self.find_bar.setObjectName('learn-find-bar')
        find_layout = QHBoxLayout(self.find_bar)
        find_layout.setContentsMargins(8, 4, 8, 4)
        find_layout.setSpacing(6)
        find_icon_lbl = QLabel('页内查找')
        find_icon_lbl.setObjectName('small-label')
        find_layout.addWidget(find_icon_lbl)
        self.find_input = QLineEdit()
        self.find_input.setPlaceholderText('输入关键字定位（Enter 下一处，Shift+Enter 上一处，Esc 关闭）')
        self.find_input.setClearButtonEnabled(True)
        self.find_input.setFixedHeight(26)
        self._find_timer = QTimer(self)
        self._find_timer.setSingleShot(True)
        self._find_timer.setInterval(120)
        self._find_timer.timeout.connect(self._run_in_doc_find)
        self.find_input.textChanged.connect(self._on_find_input_changed)
        self.find_input.returnPressed.connect(lambda: self._step_match(1))
        find_layout.addWidget(self.find_input, 1)
        self.find_count_label = QLabel('0 / 0')
        self.find_count_label.setObjectName('small-label')
        find_layout.addWidget(self.find_count_label)
        self.find_prev_btn = QPushButton('↑ 上一处')
        apply_button(self.find_prev_btn, 'ghost', compact=True)
        self.find_prev_btn.clicked.connect(lambda: self._step_match(-1))
        find_layout.addWidget(self.find_prev_btn)
        self.find_next_btn = QPushButton('↓ 下一处')
        apply_button(self.find_next_btn, 'ghost', compact=True)
        self.find_next_btn.clicked.connect(lambda: self._step_match(1))
        find_layout.addWidget(self.find_next_btn)
        self.find_close_btn = QPushButton('×')
        self.find_close_btn.setProperty('iconSquare', True)
        self.find_close_btn.setFixedSize(24, 24)
        self.find_close_btn.setToolTip('关闭页内查找 (Esc)')
        self.find_close_btn.clicked.connect(self._close_find_bar)
        find_layout.addWidget(self.find_close_btn)
        self.find_bar.hide()
        detail.addWidget(self.find_bar)

        # ── Main Content Stack (0: Text, 1: Excel/CSV, 2: Word) ──────────
        self.content_stack = QStackedWidget()

        # Page 0: Plain text
        self.content_view = QPlainTextEdit()
        self.content_view.setReadOnly(True)
        self.content_view.setObjectName('private-content')
        from ui.text_actions import install_text_actions
        install_text_actions(
            self.content_view,
            language=lambda: self.language,
            edit_action=lambda: self.edit_btn.click() if self.edit_btn.isVisible() else None,
        )
        self.content_stack.addWidget(self.content_view)

        # Page 1: Redesigned Excel / CSV Workbench
        table_page = QWidget()
        table_layout = QVBoxLayout(table_page)
        table_layout.setContentsMargins(0, 0, 0, 0)
        table_layout.setSpacing(6)

        # Filter + View Options Toolbar (single compact row)
        filter_row = QHBoxLayout()
        filter_row.setContentsMargins(0, 0, 0, 0)
        filter_row.setSpacing(6)
        self.filter_column = QComboBox()
        self.filter_column.setMinimumWidth(110)
        self.filter_column.setMaximumWidth(190)
        self.filter_column.currentIndexChanged.connect(self._apply_sheet_filter)
        self.sheet_filter = QLineEdit()
        self.sheet_filter.setPlaceholderText('表内筛选（支持「列名:值」空格多条件，回车固定为芯片）')
        self.sheet_filter.setClearButtonEnabled(True)
        self.sheet_filter.setFixedHeight(28)
        self._sheet_filter_timer = QTimer(self)
        self._sheet_filter_timer.setSingleShot(True)
        self._sheet_filter_timer.setInterval(150)
        self._sheet_filter_timer.timeout.connect(self._apply_sheet_filter)
        self.sheet_filter.textChanged.connect(lambda *_: self._sheet_filter_timer.start())
        self.sheet_filter.returnPressed.connect(self._add_column_filter_rule)

        self.add_filter_rule_btn = QPushButton('+ 条件')
        self.add_filter_rule_btn.setToolTip('将当前列与关键字固定为多列 AND 筛选条件')
        apply_button(self.add_filter_rule_btn, 'secondary', compact=True)
        self.add_filter_rule_btn.clicked.connect(self._add_column_filter_rule)

        self.clear_filters_btn = QPushButton('清空')
        apply_button(self.clear_filters_btn, 'ghost', compact=True)
        self.clear_filters_btn.clicked.connect(self._clear_all_sheet_filters)
        self.clear_filters_btn.hide()

        self.sort_menu_btn = QPushButton('排序')
        apply_button(self.sort_menu_btn, 'secondary', compact=True)
        self.sort_menu_btn.setToolTip('全表排序：数值优先、中文按拼音 A→Z、空值始终置底')
        self._sort_menu = QMenu(self.sort_menu_btn)
        self._sort_menu.aboutToShow.connect(self._populate_sort_menu)
        self.sort_menu_btn.setMenu(self._sort_menu)

        self.wrap_toggle_btn = QPushButton('自动换行')
        self.wrap_toggle_btn.setCheckable(True)
        self.wrap_toggle_btn.setProperty('toggleChip', True)
        apply_button(self.wrap_toggle_btn, 'secondary', compact=True)
        self.wrap_toggle_btn.toggled.connect(self._on_wrap_toggled)

        self.freeze_toggle_btn = QPushButton('冻结首列')
        self.freeze_toggle_btn.setCheckable(True)
        self.freeze_toggle_btn.setProperty('toggleChip', True)
        apply_button(self.freeze_toggle_btn, 'secondary', compact=True)
        self.freeze_toggle_btn.toggled.connect(self._on_freeze_toggled)

        self.columns_menu_btn = QPushButton('列与表头')
        apply_button(self.columns_menu_btn, 'secondary', compact=True)
        self._columns_menu = QMenu(self.columns_menu_btn)
        self._columns_menu.aboutToShow.connect(self._populate_columns_menu)
        self.columns_menu_btn.setMenu(self._columns_menu)

        filter_row.addWidget(self.filter_column, 0)
        filter_row.addWidget(self.sheet_filter, 1)
        filter_row.addWidget(self.add_filter_rule_btn, 0)
        filter_row.addWidget(self.clear_filters_btn, 0)
        filter_row.addWidget(self.sort_menu_btn, 0)
        filter_row.addWidget(self.wrap_toggle_btn, 0)
        filter_row.addWidget(self.freeze_toggle_btn, 0)
        filter_row.addWidget(self.columns_menu_btn, 0)
        table_layout.addLayout(filter_row)

        # Dynamic Filter Chips Row (hidden when empty)
        self._filter_chips_host = QWidget()
        self._filter_chips_layout = QHBoxLayout(self._filter_chips_host)
        self._filter_chips_layout.setContentsMargins(0, 0, 0, 0)
        self._filter_chips_layout.setSpacing(6)
        self._filter_chips_layout.addStretch(1)
        self._filter_chips_host.hide()
        table_layout.addWidget(self._filter_chips_host)

        # Excel-Style Cell Preview & Quick Edit Bar (Formula Bar)
        formula_bar = QFrame()
        formula_bar.setObjectName('learn-formula-bar')
        formula_layout = QHBoxLayout(formula_bar)
        formula_layout.setContentsMargins(6, 4, 6, 4)
        formula_layout.setSpacing(6)
        self.cell_ref_badge = QLabel('未选中')
        self.cell_ref_badge.setObjectName('learn-cell-ref')
        formula_layout.addWidget(self.cell_ref_badge)

        self.cell_formula_edit = QLineEdit()
        self.cell_formula_edit.setPlaceholderText('点击单元格在此查看完整内容；可直接修改并回车保存，或双击表格快速复制')
        self.cell_formula_edit.setFixedHeight(26)
        self.cell_formula_edit.textEdited.connect(self._on_formula_edited)
        self.cell_formula_edit.returnPressed.connect(self._save_formula_edit)
        formula_layout.addWidget(self.cell_formula_edit, 1)

        self.formula_copy_btn = QPushButton('复制')
        apply_button(self.formula_copy_btn, 'ghost', compact=True)
        self.formula_copy_btn.setToolTip('复制当前选中单元格完整内容')
        self.formula_copy_btn.clicked.connect(self._copy_table_cell_action)
        formula_layout.addWidget(self.formula_copy_btn)

        self.formula_save_btn = QPushButton('保存')
        apply_button(self.formula_save_btn, 'primary', compact=True)
        self.formula_save_btn.setEnabled(False)
        self.formula_save_btn.clicked.connect(self._save_formula_edit)
        formula_layout.addWidget(self.formula_save_btn)

        self.formula_expand_btn = QPushButton('多行编辑')
        apply_button(self.formula_expand_btn, 'secondary', compact=True)
        self.formula_expand_btn.setToolTip('在多行弹窗中查看或编辑长文本单元格 (F2)')
        self.formula_expand_btn.clicked.connect(self._edit_table_cell)
        formula_layout.addWidget(self.formula_expand_btn)
        table_layout.addWidget(formula_bar)

        # Table Body
        self.table_view = _WorkbookTable()
        self.table_view.setObjectName('private-workbook-table')
        self.table_view.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table_view.horizontalHeader().setSectionsClickable(True)
        self.table_view.horizontalHeader().sectionClicked.connect(self._on_column_header_clicked)
        self.table_view.horizontalHeader().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table_view.horizontalHeader().customContextMenuRequested.connect(self._show_column_header_menu)
        try:
            from ui.design_system import apply_list_header
            apply_list_header(self.table_view.horizontalHeader())
        except Exception:
            pass
        self._table_autofit = autofit_columns(self.table_view)
        self._table_autofit.watch_header(self.table_view.frozen.horizontalHeader())
        self.table_view.cellClicked.connect(self._on_table_cell_clicked)
        self.table_view.cellDoubleClicked.connect(self._open_table_cell)
        self.table_view.currentCellChanged.connect(self._on_current_cell_changed)
        self.table_view.copy_selection_requested.connect(self._copy_selected_cells)
        self.table_view.edit_cell_requested.connect(self._focus_or_edit_current_cell)
        self.table_view.customContextMenuRequested.connect(self._show_table_context_menu)
        self.table_view.frozen_context_requested.connect(self._show_table_context_menu)
        table_layout.addWidget(self.table_view, 1)

        # Excel-Style Bottom Bar: Sheet Tabs (left) + Stats, Pagination & Copy Menu (right)
        footer_bar = QFrame()
        footer_bar.setObjectName('learn-sheet-footer')
        footer_layout = QHBoxLayout(footer_bar)
        footer_layout.setContentsMargins(6, 3, 6, 3)
        footer_layout.setSpacing(8)

        self.sheet_tabs = QTabBar()
        self.sheet_tabs.setShape(QTabBar.Shape.RoundedSouth)
        self.sheet_tabs.setExpanding(False)
        self.sheet_tabs.setUsesScrollButtons(True)
        self.sheet_tabs.currentChanged.connect(self._choose_sheet)
        footer_layout.addWidget(self.sheet_tabs, 0)

        footer_layout.addStretch(1)

        self.table_status = QLabel()
        self.table_status.setObjectName('small-label')
        footer_layout.addWidget(self.table_status)

        self.page_prev_btn = QPushButton('上一页')
        apply_button(self.page_prev_btn, 'ghost', compact=True)
        self.page_prev_btn.clicked.connect(lambda: self._step_workbook_page(-1))
        self.page_info_label = QLabel('')
        self.page_info_label.setObjectName('small-label')
        self.page_next_btn = QPushButton('下一页')
        apply_button(self.page_next_btn, 'ghost', compact=True)
        self.page_next_btn.clicked.connect(lambda: self._step_workbook_page(1))
        for w in (self.page_prev_btn, self.page_info_label, self.page_next_btn):
            w.hide()
            footer_layout.addWidget(w)

        self.copy_menu_btn = QPushButton('复制')
        apply_button(self.copy_menu_btn, 'secondary', compact=True)
        copy_menu = QMenu(self.copy_menu_btn)
        copy_menu.addAction('复制选中区域 (Ctrl+C)', self._copy_selected_cells)
        copy_menu.addAction('复制当前单元格', self._copy_table_cell_action)
        self.copy_row_btn = copy_menu.addAction('复制整行', self._copy_current_row)
        self.copy_visible_btn = copy_menu.addAction('复制当前筛选结果', self._copy_visible_table)
        self.copy_all_btn = copy_menu.addAction('复制整表', self._copy_all_table)
        self.copy_menu_btn.setMenu(copy_menu)
        footer_layout.addWidget(self.copy_menu_btn)

        table_layout.addWidget(footer_bar)
        self.content_stack.addWidget(table_page)

        # Page 2: Upgraded Word Reader / Editor
        word_page = QWidget()
        word_layout = QVBoxLayout(word_page)
        word_layout.setContentsMargins(0, 0, 0, 0)
        word_layout.setSpacing(6)
        word_bar = QHBoxLayout()
        word_bar.setContentsMargins(0, 0, 0, 0)
        word_bar.setSpacing(8)
        self.word_status = QLabel('Word 阅读模式 · 已按原文顺序还原标题与表格')
        self.word_status.setObjectName('small-label')
        word_bar.addWidget(self.word_status, 1)
        self.word_mode_btn = QPushButton('进入编辑')
        apply_button(self.word_mode_btn, 'secondary', compact=True)
        self.word_mode_btn.clicked.connect(self._toggle_word_edit_mode)
        word_bar.addWidget(self.word_mode_btn)
        self.save_word_btn = QPushButton('保存修改')
        apply_button(self.save_word_btn, 'primary', compact=True)
        self.save_word_btn.clicked.connect(self._save_word_document)
        self.save_word_btn.hide()
        word_bar.addWidget(self.save_word_btn)
        self.export_word_btn = QPushButton('导出 DOCX')
        apply_button(self.export_word_btn, 'secondary', compact=True)
        self.export_word_btn.clicked.connect(self._export_word_document)
        word_bar.addWidget(self.export_word_btn)
        word_layout.addLayout(word_bar)

        self.word_view = QTextEdit()
        self.word_view.setObjectName('private-word-view')
        self.word_view.setAcceptRichText(True)
        self.word_view.setReadOnly(True)
        word_layout.addWidget(self.word_view, 1)
        self.content_stack.addWidget(word_page)

        detail.addWidget(self.content_stack, 1)

        splitter.addWidget(right)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        install_splitter_prefs(
            splitter,
            defaults=[300, 740],
            defaults_for_extent=lambda extent: [300, max(380, extent - 300)],
            page_id='personal-knowledge',
            tab_id='list-detail-v2',
            min_sizes=[240, 380],
            accessible_name='个人资料列表/详情分隔',
        )
        root.addWidget(splitter, 1)

    def _install_shortcuts(self):
        self._sc_find = QShortcut(QKeySequence.StandardKey.Find, self)
        self._sc_find.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._sc_find.activated.connect(self._open_find_bar)

        self._sc_next = QShortcut(QKeySequence(Qt.Key.Key_F3), self)
        self._sc_next.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._sc_next.activated.connect(lambda: self._step_match(1))

        self._sc_prev = QShortcut(QKeySequence(Qt.KeyboardModifier.ShiftModifier | Qt.Key.Key_F3), self)
        self._sc_prev.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._sc_prev.activated.connect(lambda: self._step_match(-1))

        self._sc_esc = QShortcut(QKeySequence(Qt.Key.Key_Escape), self.find_bar)
        self._sc_esc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._sc_esc.activated.connect(self._close_find_bar)

        self._sc_find_prev_ret = QShortcut(
            QKeySequence(Qt.KeyboardModifier.ShiftModifier | Qt.Key.Key_Return), self.find_input
        )
        self._sc_find_prev_ret.setContext(Qt.ShortcutContext.WidgetShortcut)
        self._sc_find_prev_ret.activated.connect(lambda: self._step_match(-1))
        self._sc_find_prev_ent = QShortcut(
            QKeySequence(Qt.KeyboardModifier.ShiftModifier | Qt.Key.Key_Enter), self.find_input
        )
        self._sc_find_prev_ent.setContext(Qt.ShortcutContext.WidgetShortcut)
        self._sc_find_prev_ent.activated.connect(lambda: self._step_match(-1))

    def apply_layout_mode(self, mode, low_height=False):
        from ui.responsive import set_subtitle_visible
        set_subtitle_visible(getattr(self, 'page_subtitle', None), low_height)

    def set_language(self, language):
        self.language = language
        zh = language == 'zh'
        self.search_edit.setPlaceholderText(
            '搜索：中文 / 音节全拼 / 标题首字母 / 多词组合（如：车险 生产）'
            if zh else 'Search text, pinyin, or multi-term query…'
        )
        self.note.setText(
            '懒人模式：整篇粘贴或导入 Excel/CSV/Word/文本，自动整理并支持离线全文搜索。'
            if zh else
            'Paste or import Excel/CSV/Word/text files for automatic offline organization and search.'
        )

    def all_entries(self):
        return merge_knowledge_entries(self._seed_entries, self._custom_entries)

    # ── Search & Left List Grouping ──────────────────────────────────────

    def _on_search_changed(self, _text):
        self._search_debounce.start()

    def _do_search(self):
        self._find_local_override = False
        self._refresh()

    def _on_category_changed(self, _index):
        self._refresh()

    def _refresh(self, *_args, preserve_detail: bool = False):
        if not hasattr(self, 'entry_list'):
            return
        all_items = self.all_entries()
        query = self.search_edit.text().strip()
        category = self.category_combo.currentData() or 'all'
        current_id = self._current.get('id') if self._current else None
        current_group_key = workbook_group(self._current) if (self._current and self._current.get('content_type') == 'workbook_sheet') else None

        self._detailed_hits = search_entries_detailed(all_items, query, category)
        self._filtered = [item['entry'] for item in self._detailed_hits]
        self._grouped_items = group_knowledge_results(self._detailed_hits, all_items, query)

        self.entry_list.blockSignals(True)
        self.entry_list.clear()
        selected_item = None
        first_item = None
        from tools.list_pin import decorate_title

        for grp in self._grouped_items:
            primary = grp['primary']
            is_wb_group = grp['kind'] == 'workbook_group'
            sheets = grp['sheets']
            pinned = bool(grp['pinned'])
            cat_label = CATEGORIES.get(primary.get('category'), CATEGORIES['other'])
            src_label = '已更新' if primary.get('builtin_source') else ('内置' if primary.get('builtin') else '我的')
            pin_tag = ' · 置顶' if pinned else ''

            if is_wb_group and len(sheets) > 1:
                raw_title = workbook_display_name(primary)
                title = decorate_title(raw_title, pinned)
                file_type = primary.get('file_type') or 'EXCEL'
                hit_tag = ''
                if query:
                    if grp['total_hits'] > 0:
                        hit_tag = f" · 命中 {grp['matched_sheet_count']}表 {grp['total_hits']}行"
                    else:
                        hit_tag = f" · 命中 {grp['matched_sheet_count']}表"
                meta = f'{file_type} · {len(sheets)} 个表 · {cat_label} · {src_label}{pin_tag}{hit_tag}'
            elif is_wb_group:
                raw_title = primary.get('title') or workbook_display_name(primary)
                title = decorate_title(raw_title, pinned)
                file_type = primary.get('file_type') or 'EXCEL'
                row_cnt = max(0, len(primary.get('rows') or []) - (1 if workbook_header_row_index(primary) is not None else 0))
                hit_tag = f" · 命中 {grp['total_hits']}行" if (query and grp['total_hits'] > 0) else ''
                meta = f'{file_type} · {row_cnt}行 · {cat_label} · {src_label}{pin_tag}{hit_tag}'
            else:
                raw_title = primary.get('title') or '未命名'
                title = decorate_title(raw_title, pinned)
                file_type = primary.get('file_type') or 'TXT'
                hit_tag = f" · 命中 {grp['total_hits']}处" if (query and grp['total_hits'] > 0) else ''
                meta = f'{file_type} · {cat_label} · {src_label}{pin_tag}{hit_tag}'

            lines = [title, meta]
            snippet = str(grp.get('snippet') or '').strip()
            if query and snippet:
                lines.append(f'↳ {snippet}')
            item = QListWidgetItem('\n'.join(lines))

            if is_wb_group:
                sheet_names = ' / '.join(str(s.get('sheet_name') or '') for s in sheets[:8])
                tooltip = f"工作簿：{primary.get('source', '')}\n工作表（{len(sheets)}）：{sheet_names}"
                if primary.get('source_path'):
                    tooltip += f"\n原路径：{primary.get('source_path')}"
            else:
                tooltip = str(primary.get('content') or '')[:600]
                if primary.get('source_path'):
                    tooltip = f"原路径：{primary.get('source_path')}\n\n" + tooltip
            if pinned:
                tooltip = '【已置顶】\n' + tooltip
            item.setToolTip(tooltip)
            item.setData(Qt.ItemDataRole.UserRole, primary)
            item.setData(self._ROLE_GROUP, grp)
            self.entry_list.addItem(item)

            if first_item is None:
                first_item = item
            if is_wb_group and current_group_key and grp['group_key'] == current_group_key:
                selected_item = item
            elif not is_wb_group and current_id and primary.get('id') == current_id:
                selected_item = item

        total_groups = len(self._grouped_items)
        total_entries = len(self._filtered)
        if total_groups != total_entries:
            self.result_count.setText(f'{total_groups} 项（{total_entries} 表/条）')
        else:
            self.result_count.setText(f'{total_groups} 条')

        if self.entry_list.count():
            pick = first_item if (query and not preserve_detail) else (selected_item or first_item)
            selected_item = pick
            self.entry_list.setCurrentItem(selected_item)
        self.entry_list.blockSignals(False)

        if selected_item is None:
            self._show_entry_detail(None)
            return

        grp = selected_item.data(self._ROLE_GROUP)
        self._current_group = grp
        self._sheet_hit_counts = dict((grp or {}).get('matched_sheets') or {})
        target_entry = grp['primary'] if grp else selected_item.data(Qt.ItemDataRole.UserRole)
        # Preserve currently viewed sheet when still in the same workbook and not switching due to new search hit
        if (
            not query
            and grp
            and grp['kind'] == 'workbook_group'
            and current_id
            and any(s.get('id') == current_id for s in grp['sheets'])
        ):
            target_entry = next(s for s in grp['sheets'] if s.get('id') == current_id)

        if preserve_detail and self._current and target_entry and target_entry.get('id') == self._current.get('id'):
            self._sync_header_actions(target_entry)
            return

        if self._current and target_entry and target_entry.get('id') == self._current.get('id'):
            if target_entry.get('content_type') == 'workbook_sheet':
                self._load_sheet_tabs(target_entry)
                self._rebuild_workbook_view(reset_page=True)
            else:
                self._sync_find_bar_with_global_search()
        else:
            self._show_entry_detail(target_entry, group=grp)

    def _show_entry(self, current, _previous=None):
        if not current:
            self._show_entry_detail(None)
            return
        grp = current.data(self._ROLE_GROUP)
        entry = grp['primary'] if isinstance(grp, dict) else current.data(Qt.ItemDataRole.UserRole)
        self._show_entry_detail(entry, group=grp)

    def _on_entry_double_clicked(self, item):
        entry = item.data(Qt.ItemDataRole.UserRole) if item else None
        if not isinstance(entry, dict):
            return
        title = str(entry.get('title') or '未命名')
        if entry.get('content_type') == 'workbook_sheet':
            QToolTip.showText(QCursor.pos(), f'已打开「{title}」，双击右侧单元格即可快速复制', self.entry_list)
            return
        text = str(entry.get('content') or '')
        if not text:
            return
        QApplication.clipboard().setText(text)
        preview = ' '.join(text.split())
        if len(preview) > 40:
            preview = preview[:39] + '…'
        toast = f'✓ 已复制「{title}」：{preview}'
        QToolTip.showText(QCursor.pos(), toast, self.entry_list)
        if hasattr(self, 'meta_label'):
            self.meta_label.setText(toast)

    def _entry_source_path(self, entry: dict | None) -> str:
        if not isinstance(entry, dict):
            return ''
        direct = str(entry.get('source_path') or '').strip()
        if direct:
            return direct
        if entry.get('content_type') == 'workbook_sheet':
            gkey = workbook_group(entry)
            for cand in self.all_entries():
                if cand.get('content_type') == 'workbook_sheet' and workbook_group(cand) == gkey:
                    sp = str(cand.get('source_path') or '').strip()
                    if sp:
                        return sp
        return ''

    def _sync_header_actions(self, entry: dict | None):
        if not entry:
            for w in (
                self.sync_source_btn, self.open_source_btn, self.edit_btn,
                self.copy_btn, self.export_menu_btn, self.update_btn, self.more_entry_btn,
            ):
                w.hide()
            return
        is_table = entry.get('content_type') == 'workbook_sheet'
        is_word = entry.get('content_type') == 'word_document'
        src_path = self._entry_source_path(entry)
        src_exists = bool(src_path and os.path.exists(src_path))

        self.sync_source_btn.setVisible(bool(src_path))
        self.sync_source_btn.setToolTip(
            f'从原文件同步：{src_path}' if src_exists else f'原文件已移动（{src_path}），点击重新选择文件同步'
        )
        self.open_source_btn.setVisible(src_exists)
        self.edit_btn.setVisible(not is_table and not is_word)
        self.copy_btn.setVisible(not is_table)
        self.copy_btn.setEnabled(True)
        self.export_menu_btn.setVisible(is_table)
        self.update_btn.setVisible(True)
        self.more_entry_btn.setVisible(True)

        # Rebuild "更多" menu cleanly
        self._more_entry_menu.clear()
        self._more_entry_menu.addAction('编辑标题 / 分类 / 标签', self._edit_entry_meta)
        if is_table:
            self._more_entry_menu.addAction('复制整张工作表', self._copy_all_table)
        self._more_entry_menu.addAction('页内查找 (Ctrl+F)', self._open_find_bar)
        if not entry.get('builtin'):
            self._more_entry_menu.addSeparator()
            del_label = '恢复内置原版' if entry.get('builtin_source') else '删除'
            self._more_entry_menu.addAction(del_label, self._delete_entry)
            self.delete_btn.setText(del_label)

    def _show_entry_detail(self, entry, *, group: dict | None = None):
        same_sheet = bool(entry and self._current and entry.get('id') == self._current.get('id'))
        self._current = entry
        if group is not None:
            self._current_group = group
            self._sheet_hit_counts = dict(group.get('matched_sheets') or {})
        self._word_editing = False

        if not self._current:
            self.title_label.setText('没有匹配内容')
            self.category_badge.clear()
            self.sensitive_badge.hide()
            self.meta_label.clear()
            self.content_view.clear()
            self.table_view.clear()
            self.table_view.setRowCount(0)
            self.table_view.setColumnCount(0)
            self.table_view.sync_frozen_geometry()
            self.sheet_tabs.hide()
            self.table_status.clear()
            self.find_bar.hide()
            self._sync_header_actions(None)
            return

        entry = self._current
        is_table = entry.get('content_type') == 'workbook_sheet'
        is_word = entry.get('content_type') == 'word_document'
        full_title = str(entry.get('title') or '未命名')
        shown_title = (full_title[:47] + '…') if len(full_title) > 48 else full_title
        self.title_label.setText(shown_title)
        self.title_label.setToolTip(full_title)
        self.category_badge.setText(CATEGORIES.get(entry.get('category'), CATEGORIES['other']))
        self.sensitive_badge.setVisible(bool(entry.get('sensitive')))

        if entry.get('builtin'):
            source_kind = '内置资料'
        elif entry.get('builtin_source'):
            source_kind = '内置 · 已更新'
        elif is_table:
            source_kind = 'CSV 表格' if entry.get('file_type') == 'CSV' else 'Excel 表格'
        elif is_word:
            source_kind = 'Word 文档'
        else:
            source_kind = '我的笔记'
        sheet_meta = f" · 工作表：{entry.get('sheet_name')}" if is_table and entry.get('sheet_name') else ''
        updated_str = str(entry.get('updated_at') or '').replace('T', ' ')
        self.meta_label.setText(
            f"{source_kind} · 来源：{entry.get('source', '手工新增')}{sheet_meta} · {updated_str}"
        )

        self._sync_header_actions(entry)

        if is_table:
            self._load_sheet_tabs(entry)
            if not same_sheet:
                self.sheet_filter.blockSignals(True)
                self.sheet_filter.clear()
                self.sheet_filter.blockSignals(False)
                self.filter_column.blockSignals(True)
                self.filter_column.setCurrentIndex(0)
                self.filter_column.blockSignals(False)
                self._column_filter_rules = []
                self._rebuild_filter_chips()
                self._reset_formula_bar()
            self._show_workbook(entry, reset_page=not same_sheet)
            self.content_stack.setCurrentIndex(1)
        elif is_word:
            self._set_word_edit_mode(False)
            if entry.get('document_html'):
                self.word_view.setHtml(entry.get('document_html'))
            else:
                self.word_view.setPlainText(entry.get('content', ''))
            self.content_stack.setCurrentIndex(2)
            self._sync_find_bar_with_global_search()
        else:
            self.content_view.setPlainText(entry.get('content', ''))
            self.content_stack.setCurrentIndex(0)
            self._sync_find_bar_with_global_search()

    def _load_sheet_tabs(self, entry):
        self._sheet_entries = [
            candidate for candidate in self.all_entries()
            if candidate.get('content_type') == 'workbook_sheet'
            and workbook_group(candidate) == workbook_group(entry)
        ]
        if not self._sheet_entries:
            self._sheet_entries = [entry]
        query = self.search_edit.text().strip() if hasattr(self, 'search_edit') else ''
        self.sheet_tabs.blockSignals(True)
        while self.sheet_tabs.count():
            self.sheet_tabs.removeTab(0)
        for index, sheet in enumerate(self._sheet_entries):
            name = str(sheet.get('sheet_name') or 'Sheet')
            sid = sheet.get('id')
            if query and sid in self._sheet_hit_counts:
                cnt = int(self._sheet_hit_counts.get(sid) or 0)
                tab_label = f'{name} ({cnt})' if cnt > 0 else f'{name} ★'
            else:
                tab_label = name
            self.sheet_tabs.addTab(tab_label)
            self.sheet_tabs.setTabToolTip(index, f'工作表：{name}')
            if sid == entry.get('id'):
                self.sheet_tabs.setCurrentIndex(index)
        self.sheet_tabs.setVisible(len(self._sheet_entries) > 1)
        self.sheet_tabs.blockSignals(False)

    def _choose_sheet(self, index):
        if not 0 <= index < len(self._sheet_entries):
            return
        entry = self._sheet_entries[index]
        if self._current and entry.get('id') == self._current.get('id'):
            return
        self._show_entry_detail(entry)

    # ── In-Document Match Navigator (Text / Word / Excel) ────────────────

    def _active_find_query(self) -> str:
        if self._find_local_override:
            return self.find_input.text().strip()
        return self.search_edit.text().strip() if hasattr(self, 'search_edit') else ''

    def _open_find_bar(self):
        if not self._current:
            return
        self.find_bar.show()
        if not self.find_input.text().strip() and self.search_edit.text().strip():
            self.find_input.blockSignals(True)
            self.find_input.setText(self.search_edit.text().strip())
            self.find_input.blockSignals(False)
        self.find_input.setFocus()
        self.find_input.selectAll()
        self._run_in_doc_find()

    def _close_find_bar(self):
        self._find_local_override = False
        self.find_input.blockSignals(True)
        self.find_input.clear()
        self.find_input.blockSignals(False)
        self.find_bar.hide()
        if self._current:
            if self._current.get('content_type') == 'workbook_sheet':
                self._apply_table_highlights()
            else:
                self._sync_find_bar_with_global_search()

    def _on_find_input_changed(self, _text):
        self._find_local_override = True
        self._find_timer.start()

    def _sync_find_bar_with_global_search(self):
        if not self._current:
            return
        q = self.search_edit.text().strip()
        if not self._find_local_override:
            self.find_input.blockSignals(True)
            self.find_input.setText(q)
            self.find_input.blockSignals(False)
        self._run_in_doc_find(auto_toggle_bar=True)

    def _run_in_doc_find(self, *, auto_toggle_bar: bool = False):
        entry = self._current
        if not entry:
            return
        query = self._active_find_query()
        self._find_index = 0
        if entry.get('content_type') == 'workbook_sheet':
            self._apply_table_highlights(jump_current=bool(query))
            total = len(self._find_table_matches)
            self._update_find_counter(total)
            if auto_toggle_bar and not self._find_local_override:
                self.find_bar.setVisible(bool(query and total > 0))
            return

        from ui.search_highlight import (
            apply_text_match_index,
            clear_text_highlights,
            collect_literal_spans,
            collect_text_spans,
        )
        editor = self.word_view if entry.get('content_type') == 'word_document' else self.content_view
        if not query:
            clear_text_highlights(editor)
            self._find_text_spans = []
            self._update_find_counter(0)
            if auto_toggle_bar and not self._find_local_override:
                self.find_bar.hide()
            return
        spans = (
            collect_literal_spans(editor, query)
            if self._find_local_override
            else collect_text_spans(editor, query)
        )
        self._find_text_spans = spans
        if spans:
            apply_text_match_index(editor, spans, 0, take_focus=False)
        else:
            clear_text_highlights(editor)
        self._update_find_counter(len(spans))
        if auto_toggle_bar and not self._find_local_override:
            self.find_bar.setVisible(bool(spans))

    def _update_find_counter(self, total: int):
        if total <= 0:
            self.find_count_label.setText('0 / 0')
            self.find_prev_btn.setEnabled(False)
            self.find_next_btn.setEnabled(False)
        else:
            self.find_count_label.setText(f'{self._find_index + 1} / {total}')
            self.find_prev_btn.setEnabled(total > 1)
            self.find_next_btn.setEnabled(total > 1)

    def _step_match(self, delta: int):
        entry = self._current
        if not entry:
            return
        if entry.get('content_type') == 'workbook_sheet':
            total = len(self._find_table_matches)
            if total <= 0:
                return
            self._find_index = (self._find_index + delta) % total
            self._focus_table_match(self._find_index)
            self._update_find_counter(total)
            return

        total = len(self._find_text_spans)
        if total <= 0:
            return
        self._find_index = (self._find_index + delta) % total
        from ui.search_highlight import apply_text_match_index
        editor = self.word_view if entry.get('content_type') == 'word_document' else self.content_view
        apply_text_match_index(editor, self._find_text_spans, self._find_index, take_focus=False)
        self._update_find_counter(total)

    def _focus_table_match(self, match_idx: int):
        if not 0 <= match_idx < len(self._find_table_matches):
            return
        filtered_pos, col = self._find_table_matches[match_idx]
        target_page = filtered_pos // self._WORKBOOK_PAGE_SIZE
        if target_page != self._workbook_page:
            self._workbook_page = target_page
            self._render_workbook_page()
        display_row = filtered_pos - self._workbook_page * self._WORKBOOK_PAGE_SIZE
        self._paint_table_match_colors(active_match=(filtered_pos, col))
        if 0 <= display_row < self.table_view.rowCount() and 0 <= col < self.table_view.columnCount():
            item = self.table_view.item(display_row, col)
            if item is not None:
                self.table_view.setCurrentCell(display_row, col)
                self.table_view.scrollToItem(item, QAbstractItemView.ScrollHint.PositionAtCenter)

    # ── Excel / CSV Workbench Core (Full-Table Filter/Sort -> Paginate) ──

    @staticmethod
    def _column_name(index):
        value, result = index + 1, ''
        while value:
            value, remainder = divmod(value - 1, 26)
            result = chr(65 + remainder) + result
        return result

    @staticmethod
    def _display_workbook_rows(entry):
        return plaintext_workbook_rows(entry)

    def _show_workbook(self, entry, *, reset_page: bool = True):
        self._all_workbook_rows = plaintext_workbook_rows(entry)
        if reset_page or self._workbook_entry_id != entry.get('id'):
            self._workbook_page = 0
            self._workbook_entry_id = entry.get('id')
        self._populate_filter_columns(entry)
        self._rebuild_workbook_view(reset_page=reset_page)

    def _populate_filter_columns(self, entry):
        rows = self._all_workbook_rows
        column_count = max(
            int(entry.get('column_count') or 0),
            max((len(r) for r in rows[:200]), default=0),
        )
        header_idx = workbook_header_row_index(entry)
        header_row = rows[header_idx] if (header_idx is not None and header_idx < len(rows)) else []

        self.filter_column.blockSignals(True)
        prev_data = self.filter_column.currentData()
        self.filter_column.clear()
        self.filter_column.addItem('全部列', -1)
        for col in range(column_count):
            letter = self._column_name(col)
            title = str(header_row[col]).strip() if col < len(header_row) else ''
            label = f'{letter} · {title}' if title else letter
            self.filter_column.addItem(label, col)
        restore_idx = self.filter_column.findData(prev_data)
        self.filter_column.setCurrentIndex(restore_idx if restore_idx >= 0 else 0)
        self.filter_column.blockSignals(False)

    def _compute_filtered_sorted_rows(self, entry) -> list[int]:
        rows = self._all_workbook_rows
        if not rows:
            return []
        header_idx = workbook_header_row_index(entry)
        header_row = rows[header_idx] if (header_idx is not None and header_idx < len(rows)) else []
        query = self.search_edit.text().strip() if hasattr(self, 'search_edit') else ''
        visible = workbook_visible_row_indexes(entry, query, display_rows=rows)
        visible_set = None if visible is None else set(visible)
        manually_hidden = self._hidden_rows.get(entry.get('id'), set())

        filter_col_data = self.filter_column.currentData()
        default_col = -1 if filter_col_data is None else int(filter_col_data)
        conditions: list[tuple[int, str]] = [
            (col_idx, kw.casefold()) for col_idx, _label, kw in self._column_filter_rules
        ]
        conditions.extend(self._parse_inline_sheet_filters(self.sheet_filter.text(), default_col, header_row))

        top_banner_rows: list[int] = []
        data_rows: list[int] = []
        for src_idx, row in enumerate(rows):
            if src_idx == header_idx:
                continue
            if src_idx in manually_hidden:
                continue
            if visible_set is not None and src_idx not in visible_set:
                continue
            if conditions:
                matched_all = True
                for col_idx, needle in conditions:
                    cells = row if col_idx < 0 else (row[col_idx:col_idx + 1] if col_idx < len(row) else [])
                    if not any(needle in str(cell).casefold() for cell in cells):
                        matched_all = False
                        break
                if not matched_all:
                    continue
            if header_idx is not None and src_idx < header_idx:
                top_banner_rows.append(src_idx)
            else:
                data_rows.append(src_idx)

        # Full-table sort BEFORE pagination!
        sort_col, sort_dir = self._sort_by_sheet.get(entry.get('id'), (-1, 0))
        if sort_col >= 0 and sort_dir != 0:
            from tools.pinyin_search import pinyin_full
            reverse = sort_dir < 0

            def _cell_sort_key(src_idx: int):
                row_vals = rows[src_idx]
                raw = str(row_vals[sort_col]).strip() if sort_col < len(row_vals) else ''
                if not raw:
                    return (2, 0.0, '', '')
                cleaned_num = raw.replace(',', '').replace('¥', '').replace('￥', '').replace('$', '').strip()
                if cleaned_num.endswith('%'):
                    cleaned_num = cleaned_num[:-1].strip()
                try:
                    num = float(cleaned_num)
                    if float('-inf') < num < float('inf'):
                        return (0, num, '', '')
                except ValueError:
                    pass
                return (1, 0.0, pinyin_full(raw), raw.casefold())

            # Keep empty cells at the bottom regardless of asc/desc
            non_empty = [idx for idx in data_rows if sort_col < len(rows[idx]) and str(rows[idx][sort_col]).strip()]
            empty_rows = [idx for idx in data_rows if not (sort_col < len(rows[idx]) and str(rows[idx][sort_col]).strip())]
            non_empty.sort(key=_cell_sort_key, reverse=reverse)
            data_rows = non_empty + empty_rows

        return top_banner_rows + data_rows

    def _rebuild_workbook_view(self, *, reset_page: bool = False, preserve_layout: bool = False):
        entry = self._current
        if not entry or entry.get('content_type') != 'workbook_sheet':
            return
        self._filtered_source_rows = self._compute_filtered_sorted_rows(entry)
        total_filtered = len(self._filtered_source_rows)
        total_pages = max(1, (total_filtered + self._WORKBOOK_PAGE_SIZE - 1) // self._WORKBOOK_PAGE_SIZE)
        if reset_page:
            self._workbook_page = 0
        else:
            self._workbook_page = max(0, min(self._workbook_page, total_pages - 1))
        self._render_workbook_page(preserve_layout=preserve_layout)
        self._sync_find_bar_with_global_search()

    def _render_workbook_page(self, *, preserve_layout: bool = False):
        entry = self._current
        if not entry or entry.get('content_type') != 'workbook_sheet':
            return
        rows_all = self._all_workbook_rows
        header_idx = workbook_header_row_index(entry)
        header_row = rows_all[header_idx] if (header_idx is not None and header_idx < len(rows_all)) else []
        column_count = max(
            int(entry.get('column_count') or 0),
            max((len(r) for r in rows_all[:200]), default=0),
        )

        # Preserve column widths & horizontal scroll during in-sheet sort/filter/page flip so header never bounces!
        saved_widths: dict[int, int] = {}
        saved_hscroll = 0
        if preserve_layout and self.table_view.columnCount() == column_count and column_count > 0:
            saved_widths = {c: self.table_view.columnWidth(c) for c in range(column_count) if self.table_view.columnWidth(c) > 0}
            saved_hscroll = self.table_view.horizontalScrollBar().value()

        total_filtered = len(self._filtered_source_rows)
        total_all_data = max(0, len(rows_all) - (1 if header_idx is not None else 0))
        page_size = self._WORKBOOK_PAGE_SIZE
        total_pages = max(1, (total_filtered + page_size - 1) // page_size)
        self._workbook_page = max(0, min(self._workbook_page, total_pages - 1))

        start = self._workbook_page * page_size
        end = min(total_filtered, start + page_size)
        page_src_rows = self._filtered_source_rows[start:end]
        self._workbook_row_map = page_src_rows
        self._workbook_rows = [rows_all[idx] for idx in page_src_rows]

        paginated = total_pages > 1
        self.page_prev_btn.setVisible(paginated)
        self.page_next_btn.setVisible(paginated)
        self.page_info_label.setVisible(paginated)
        if paginated:
            self.page_prev_btn.setEnabled(self._workbook_page > 0)
            self.page_next_btn.setEnabled(self._workbook_page + 1 < total_pages)
            self.page_info_label.setText(f'{self._workbook_page + 1}/{total_pages} 页')

        sort_col, sort_dir = self._sort_by_sheet.get(entry.get('id'), (-1, 0))
        self._highlighted_cells = []
        self.table_view.setUpdatesEnabled(False)
        self.table_view.frozen.setUpdatesEnabled(False)
        try:
            self.table_view.clear()
            self.table_view.setRowCount(len(page_src_rows))
            self.table_view.setColumnCount(column_count)

            try:
                from ui.theme_manager import ThemeManager
                sort_accent = QColor(ThemeManager.instance().token('PRIMARY_ACTIVE'))
            except Exception:
                sort_accent = QColor('#4F46E5')

            for col in range(column_count):
                letter = self._column_name(col)
                val = str(header_row[col]).strip() if col < len(header_row) else ''
                base_label = f'{letter} · {val}' if val else letter
                if col == sort_col and sort_dir != 0:
                    arrow = ' ↑' if sort_dir > 0 else ' ↓'
                    h_item = QTableWidgetItem(base_label + arrow)
                    h_font = h_item.font()
                    h_font.setBold(True)
                    h_item.setFont(h_font)
                    h_item.setForeground(QBrush(sort_accent))
                    h_item.setToolTip(
                        f'{base_label}（当前{"升序 ↑" if sort_dir > 0 else "降序 ↓"}：数值优先，中文按拼音，空值置底；右键可切换或取消排序）'
                    )
                else:
                    h_item = QTableWidgetItem(base_label)
                    h_item.setToolTip(f'{base_label}（单击选中整列，右键排序/筛选/隐藏）')
                self.table_view.setHorizontalHeaderItem(col, h_item)
            self.table_view.setVerticalHeaderLabels([str(src_idx + 1) for src_idx in page_src_rows])

            styles = entry.get('cell_styles', {})
            try:
                from ui.theme_manager import ThemeManager
                banner_bg = QColor(ThemeManager.instance().token('PRIMARY_SOFT'))
            except Exception:
                banner_bg = QColor('#EEF0FF')

            for disp_row, src_idx in enumerate(page_src_rows):
                row_vals = rows_all[src_idx]
                is_banner = header_idx is not None and src_idx < header_idx
                for col in range(column_count):
                    val = str(row_vals[col]) if col < len(row_vals) else ''
                    item = QTableWidgetItem(val)
                    style = styles.get(f'{src_idx},{col}', {})
                    if style.get('bold') or is_banner:
                        font = item.font()
                        font.setBold(True)
                        item.setFont(font)
                    bg = style.get('background')
                    if bg:
                        item.setBackground(QColor(bg))
                    elif is_banner:
                        item.setBackground(banner_bg)
                    if val:
                        item.setToolTip(val[:1200])
                    self.table_view.setItem(disp_row, col, item)

            hidden_cols = self._hidden_columns.get(entry.get('id'), set())
            for col in range(column_count):
                self.table_view.setColumnHidden(col, col in hidden_cols)
                self.table_view.frozen.setColumnHidden(col, col != 0)

            self.table_view.horizontalHeader().setSortIndicatorShown(False)
            self.table_view.frozen.horizontalHeader().setSortIndicatorShown(False)

            if saved_widths:
                for col, width in saved_widths.items():
                    self.table_view.setColumnWidth(col, width)

            self.table_view.apply_row_heights()
        finally:
            self.table_view.setUpdatesEnabled(True)
            self.table_view.frozen.setUpdatesEnabled(True)

        if saved_widths:
            self._table_autofit.configure(saved_widths, scope=entry.get('id'))
            self.table_view.horizontalScrollBar().setValue(saved_hscroll)
        else:
            self._table_autofit.configure({}, scope=entry.get('id'))
        self.table_view.sync_frozen_geometry()
        self._sync_sort_button()

        hidden_row_cnt = len(self._hidden_rows.get(entry.get('id'), set()))
        hidden_col_cnt = len(self._hidden_columns.get(entry.get('id'), set()))
        extras = []
        sort_summary = self._current_sort_summary(entry)
        if sort_summary:
            extras.append(sort_summary)
        if self._column_filter_rules or self.sheet_filter.text().strip():
            extras.append('已筛选')
        if hidden_row_cnt:
            extras.append(f'隐藏 {hidden_row_cnt} 行')
        if hidden_col_cnt:
            extras.append(f'隐藏 {hidden_col_cnt} 列')
        extra_str = f" · {' · '.join(extras)}" if extras else ''
        self.table_status.setText(f'显示 {total_filtered:,} / {total_all_data:,} 行{extra_str}')

    def _apply_table_highlights(self, *, jump_current: bool = False):
        entry = self._current
        if not entry or entry.get('content_type') != 'workbook_sheet':
            return
        query = self._active_find_query()
        if not query:
            needles: list[str] = []
        elif self._find_local_override:
            needles = [query.casefold()]
        else:
            from tools.pinyin_search import normalize_query
            terms = [t for t in normalize_query(query).split() if t]
            needles = terms if terms else [query.casefold()]

        matches: list[tuple[int, int]] = []
        if needles:
            rows_all = self._all_workbook_rows
            col_count = self.table_view.columnCount()
            hidden_cols = self._hidden_columns.get(entry.get('id'), set())
            for f_idx, src_idx in enumerate(self._filtered_source_rows):
                row_vals = rows_all[src_idx]
                for col in range(min(col_count, len(row_vals))):
                    if col in hidden_cols:
                        continue
                    cell_low = str(row_vals[col]).casefold()
                    if cell_low and any(nd in cell_low for nd in needles):
                        matches.append((f_idx, col))

        self._find_table_matches = matches
        if matches:
            self._find_index = max(0, min(self._find_index, len(matches) - 1))
            active = matches[self._find_index]
            self._paint_table_match_colors(active_match=active)
            if jump_current:
                self._focus_table_match(self._find_index)
        else:
            self._paint_table_match_colors(active_match=None)

    def _paint_table_match_colors(self, *, active_match: tuple[int, int] | None):
        from ui.search_highlight import search_colors
        match_bg, current_bg, _mark_fg = search_colors()

        for item, old_bg in self._highlighted_cells:
            try:
                item.setBackground(old_bg)
            except RuntimeError:
                pass
        self._highlighted_cells = []

        if not self._find_table_matches:
            return
        page_start = self._workbook_page * self._WORKBOOK_PAGE_SIZE
        page_end = page_start + len(self._workbook_row_map)
        for f_idx, col in self._find_table_matches:
            if not (page_start <= f_idx < page_end):
                continue
            disp_row = f_idx - page_start
            item = self.table_view.item(disp_row, col)
            if item is None:
                continue
            self._highlighted_cells.append((item, QBrush(item.background())))
            item.setBackground(current_bg if (f_idx, col) == active_match else match_bg)

    def _step_workbook_page(self, delta: int):
        if not self._current or self._current.get('content_type') != 'workbook_sheet':
            return
        total_pages = max(1, (len(self._filtered_source_rows) + self._WORKBOOK_PAGE_SIZE - 1) // self._WORKBOOK_PAGE_SIZE)
        next_page = max(0, min(total_pages - 1, self._workbook_page + delta))
        if next_page != self._workbook_page:
            self._workbook_page = next_page
            self._render_workbook_page(preserve_layout=True)
            active = self._find_table_matches[self._find_index] if (0 <= self._find_index < len(self._find_table_matches)) else None
            self._paint_table_match_colors(active_match=active)

    def refresh_theme(self):
        entry = self._current
        if not isinstance(entry, dict):
            return
        if entry.get('content_type') == 'workbook_sheet':
            self._render_workbook_page()
            self._apply_table_highlights(jump_current=False)
        else:
            self._run_in_doc_find()

    # ── Sorting, Filtering, View Toggles & Columns/Header Menu ───────────

    def _sort_sheet(self, column: int):
        if not self._current or column < 0:
            return
        key = self._current.get('id')
        prev_col, prev_dir = self._sort_by_sheet.get(key, (-1, 0))
        if prev_col != column:
            next_state = (column, 1)      # Ascending
        elif prev_dir == 1:
            next_state = (column, -1)     # Descending
        else:
            next_state = (-1, 0)          # Restore natural order
        self._sort_by_sheet[key] = next_state
        self._rebuild_workbook_view(reset_page=True, preserve_layout=True)
        if 0 <= column < self.table_view.columnCount():
            self._on_column_header_clicked(column, keep_sort_status=True)

    def _on_wrap_toggled(self, checked: bool):
        self.table_view.set_auto_wrap(bool(checked))

    def _on_freeze_toggled(self, checked: bool):
        self.table_view.set_freeze_first_column(bool(checked))

    def _populate_columns_menu(self):
        self._columns_menu.clear()
        entry = self._current
        if not entry or entry.get('content_type') != 'workbook_sheet':
            return
        col_count = self.table_view.columnCount()
        hidden_cols = self._hidden_columns.get(entry.get('id'), set())
        hidden_rows = self._hidden_rows.get(entry.get('id'), set())

        # Header row settings submenu
        hdr_menu = self._columns_menu.addMenu('表头行设置')
        cur_hdr = workbook_header_row_index(entry)
        for cand in (0, 1, 2):
            if cand < len(self._all_workbook_rows):
                act = hdr_menu.addAction(f'第 {cand + 1} 行作为表头')
                act.setCheckable(True)
                act.setChecked(cur_hdr == cand)
                act.triggered.connect(lambda _c=False, r=cand: self._set_workbook_header_row(r))
        no_hdr_act = hdr_menu.addAction('无表头（显示全部原始行）')
        no_hdr_act.setCheckable(True)
        no_hdr_act.setChecked(cur_hdr is None)
        no_hdr_act.triggered.connect(lambda _c=False: self._set_workbook_header_row(-1))

        if hidden_cols or hidden_rows:
            self._columns_menu.addAction('恢复全部隐藏行列', self._restore_hidden_table)
        self._columns_menu.addSeparator()

        for col in range(min(col_count, 50)):
            h_item = self.table_view.horizontalHeaderItem(col)
            label = h_item.text() if h_item else self._column_name(col)
            act = self._columns_menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(col not in hidden_cols)
            act.triggered.connect(lambda checked, c=col: self._toggle_column_visible(c, checked))

    def _toggle_column_visible(self, col: int, visible: bool):
        if not self._current:
            return
        eid = self._current.get('id')
        hidden = self._hidden_columns.setdefault(eid, set())
        if visible:
            hidden.discard(col)
        else:
            hidden.add(col)
        self.table_view.setColumnHidden(col, not visible)
        self.table_view.sync_frozen_geometry()
        self._table_autofit.schedule()

    def _set_workbook_header_row(self, row_index: int):
        if not self._current or self._current.get('content_type') != 'workbook_sheet':
            return
        updated = copy.deepcopy(self._current)
        updated['header_row_index'] = int(row_index)
        if row_index >= 0:
            updated['header_rows'] = [int(row_index)]
        else:
            updated['header_rows'] = []
        self._persist_updated_entry(updated, reload_detail=False, refresh_list=False)
        self._populate_filter_columns(updated)
        self._rebuild_workbook_view(reset_page=True)

    def _add_column_filter_rule(self):
        kw = self.sheet_filter.text().strip()
        if not kw:
            return
        col_data = self.filter_column.currentData()
        col_idx = -1 if col_data is None else int(col_data)
        col_label = self.filter_column.currentText() or '全部列'
        self._append_filter_rule(col_idx, col_label, kw)
        self.sheet_filter.blockSignals(True)
        self.sheet_filter.clear()
        self.sheet_filter.blockSignals(False)

    def _append_filter_rule(self, col_idx: int, col_label: str, kw: str):
        rule = (col_idx, col_label, kw)
        if rule not in self._column_filter_rules:
            self._column_filter_rules.append(rule)
        self._rebuild_filter_chips()
        self._apply_sheet_filter()

    def _remove_column_filter_rule(self, index: int):
        if 0 <= index < len(self._column_filter_rules):
            # Move focus cleanly to search/filter input before destroying chip so focus never wraps to window pin
            if self.sheet_filter.isVisible():
                self.sheet_filter.setFocus()
            self._column_filter_rules.pop(index)
            self._rebuild_filter_chips()
            self._apply_sheet_filter()

    def _clear_all_sheet_filters(self):
        self._column_filter_rules = []
        self.sheet_filter.blockSignals(True)
        self.sheet_filter.clear()
        self.sheet_filter.blockSignals(False)
        self._rebuild_filter_chips()
        self._apply_sheet_filter()

    def _rebuild_filter_chips(self):
        while self._filter_chips_layout.count() > 1:
            item = self._filter_chips_layout.takeAt(0)
            w = item.widget() if item is not None else None
            if w is not None:
                w.hide()
                w.deleteLater()
        for idx, (_col_idx, col_label, kw) in enumerate(self._column_filter_rules):
            chip = QPushButton(f'{col_label} 包含 “{kw}”  ×')
            chip.setObjectName('req-stat-chip')
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.setToolTip('点击移除此筛选条件')
            chip.clicked.connect(lambda _checked=False, i=idx: self._remove_column_filter_rule(i))
            self._filter_chips_layout.insertWidget(idx, chip)
        has_rules = bool(self._column_filter_rules)
        self._filter_chips_host.setVisible(has_rules)
        self.clear_filters_btn.setVisible(has_rules or bool(self.sheet_filter.text().strip()))

    def _parse_inline_sheet_filters(self, raw_text: str, default_col: int, header_row: list) -> list[tuple[int, str]]:
        text = str(raw_text or '').strip()
        if not text:
            return []
        col_lookup: dict[str, int] = {}
        for idx in range(len(header_row)):
            col_lookup[self._column_name(idx).casefold()] = idx
            title = str(header_row[idx] or '').strip()
            if title:
                col_lookup[title.casefold()] = idx
        tokens = [t for t in text.split() if t]
        has_pair = any((':' in t or '：' in t) for t in tokens)
        if not has_pair:
            return [(default_col, text.casefold())]
        parsed: list[tuple[int, str]] = []
        for tok in tokens:
            if '://' in tok:
                parsed.append((default_col, tok.casefold()))
                continue
            sep = ':' if ':' in tok else ('：' if '：' in tok else '')
            if sep:
                left, right = tok.split(sep, 1)
                left_k = left.strip().casefold()
                val = right.strip().casefold()
                if not val:
                    parsed.append((default_col, tok.casefold()))
                    continue
                if left_k in col_lookup:
                    parsed.append((col_lookup[left_k], val))
                else:
                    matched_col = None
                    if left_k and not left_k.isdigit() and '.' not in left_k:
                        matched_col = next((i for name, i in col_lookup.items() if left_k in name), None)
                    if matched_col is not None:
                        parsed.append((matched_col, val))
                    else:
                        # 未命中任何列名（如 08:30:00、10.0.0.1:8080 等含冒号值）保留整串按默认列筛选
                        parsed.append((default_col, tok.casefold()))
            else:
                parsed.append((default_col, tok.casefold()))
        return parsed

    def _apply_sheet_filter(self, *_args):
        self.clear_filters_btn.setVisible(bool(self._column_filter_rules) or bool(self.sheet_filter.text().strip()))
        if self._current and self._current.get('content_type') == 'workbook_sheet':
            self._rebuild_workbook_view(reset_page=True)

    def _filter_workbook_rows(self, _entry=None):
        """Compatibility entry point for external callers."""
        self._rebuild_workbook_view(reset_page=False)

    # ── Cell Preview / Formula Bar & In-Place Editing ────────────────────

    def _reset_formula_bar(self):
        self._formula_cell = None
        self._selected_header_col = None
        self._formula_multiline = False
        self._formula_dirty = False
        self.cell_ref_badge.setText('未选中')
        self.cell_formula_edit.blockSignals(True)
        self.cell_formula_edit.clear()
        self.cell_formula_edit.setToolTip('')
        self.cell_formula_edit.setReadOnly(False)
        self.cell_formula_edit.blockSignals(False)
        self.formula_save_btn.setEnabled(False)

    def _on_current_cell_changed(self, cur_row: int, cur_col: int, _prev_row: int, _prev_col: int):
        if cur_row < 0 or cur_col < 0 or not self._current or self._current.get('content_type') != 'workbook_sheet':
            self._reset_formula_bar()
            return
        self._selected_header_col = None
        src_row = self._source_row_index(cur_row)
        self._load_formula_cell(src_row, cur_col, is_header=False)

    def _on_formula_edited(self, _text: str):
        if self._formula_cell is None or self._formula_multiline:
            return
        self._formula_dirty = True
        self.formula_save_btn.setEnabled(True)

    def _save_formula_edit(self):
        if not self._formula_dirty or self._formula_cell is None or self._formula_multiline:
            return
        src_row, col = self._formula_cell
        new_value = self.cell_formula_edit.text()
        self._apply_cell_edit_in_place(src_row, col, new_value)
        self._formula_dirty = False
        self.formula_save_btn.setEnabled(False)

    def _focus_or_edit_current_cell(self):
        if self._formula_cell is None and (self.table_view.currentRow() < 0 or self.table_view.currentColumn() < 0):
            return
        if self._formula_multiline:
            self._edit_table_cell()
        else:
            self.cell_formula_edit.setFocus()
            self.cell_formula_edit.selectAll()

    def _apply_cell_edit_in_place(self, src_row: int, col: int, new_value: str):
        if not self._current or self._current.get('content_type') != 'workbook_sheet':
            return
        raw_rows = self._current.get('rows') or []
        if not (0 <= src_row < len(raw_rows)):
            return
        old_val = str(raw_rows[src_row][col]) if col < len(raw_rows[src_row]) else ''
        if new_value == old_val:
            return
        updated = copy.deepcopy(self._current)
        row_obj = updated['rows'][src_row]
        if col >= len(row_obj):
            row_obj.extend([''] * (col + 1 - len(row_obj)))
        row_obj[col] = new_value
        updated['column_count'] = max(int(updated.get('column_count') or 0), len(row_obj))

        # Update local cache & visible QTableWidgetItem in-place WITHOUT resetting scroll/filter/sort!
        if 0 <= src_row < len(self._all_workbook_rows):
            cached = self._all_workbook_rows[src_row]
            if col >= len(cached):
                cached.extend([''] * (col + 1 - len(cached)))
            cached[col] = new_value
        if src_row in self._workbook_row_map:
            disp_row = self._workbook_row_map.index(src_row)
            item = self.table_view.item(disp_row, col)
            if item is not None:
                item.setText(new_value)
                item.setToolTip(new_value[:1200])
                if self.table_view._auto_wrap:
                    self.table_view.apply_row_heights()
        elif src_row == workbook_header_row_index(updated):
            letter = self._column_name(col)
            title = new_value.strip()
            h_item = self.table_view.horizontalHeaderItem(col)
            if h_item is not None:
                h_item.setText(f'{letter} · {title}' if title else letter)
            self._populate_filter_columns(updated)

        self._persist_updated_entry(updated, reload_detail=False, refresh_list=False)
        cell_ref = f'{self._column_name(col)}{src_row + 1}'
        self.table_status.setText(f'✓ 已保存单元格 {cell_ref}')

    def _edit_table_cell(self):
        if not self._current or self._current.get('content_type') != 'workbook_sheet':
            return
        if self._formula_cell is not None:
            src_row, column = self._formula_cell
            row = self._workbook_row_map.index(src_row) if src_row in self._workbook_row_map else -1
        elif self.table_view.currentRow() >= 0 and self.table_view.currentColumn() >= 0:
            row, column = self.table_view.currentRow(), self.table_view.currentColumn()
            src_row = self._source_row_index(row)
        else:
            show_info(self, '编辑单元格', '请先选择要修改的单元格或表头。')
            return
        raw_rows = self._all_workbook_rows
        old_value = (
            str(raw_rows[src_row][column])
            if (0 <= src_row < len(raw_rows) and 0 <= column < len(raw_rows[src_row]))
            else ''
        )

        dialog = QDialog(self)
        dialog.setWindowTitle('编辑单元格')
        clamp_dialog_geometry(dialog, 480, 260, min_width=380, min_height=200)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(f'{self._column_name(column)}{src_row + 1}：'))
        editor = QPlainTextEdit(dialog)
        editor.setPlainText(old_value)
        layout.addWidget(editor, 1)

        btn_row = QHBoxLayout()
        clear_btn = QPushButton('清空单元格', dialog)
        apply_button(clear_btn, 'danger', compact=True)
        cancel_btn = QPushButton('取消', dialog)
        apply_button(cancel_btn, 'secondary', compact=True)
        save_btn = QPushButton('保存', dialog)
        apply_button(save_btn, 'primary', compact=True)
        save_btn.setDefault(True)
        btn_row.addWidget(clear_btn)
        btn_row.addStretch(1)
        btn_row.addWidget(cancel_btn)
        btn_row.addWidget(save_btn)
        layout.addLayout(btn_row)

        decision = {'mode': None}

        def _do_save():
            decision['mode'] = 'save'
            dialog.accept()

        def _do_clear():
            decision['mode'] = 'clear'
            dialog.accept()

        save_btn.clicked.connect(_do_save)
        clear_btn.clicked.connect(_do_clear)
        cancel_btn.clicked.connect(dialog.reject)

        if dialog.exec() != QDialog.DialogCode.Accepted or not decision['mode']:
            dialog.deleteLater()
            return
        new_value = '' if decision['mode'] == 'clear' else editor.toPlainText()
        dialog.deleteLater()
        self._apply_cell_edit_in_place(src_row, column, new_value)
        is_hdr = src_row == workbook_header_row_index(self._current)
        self._load_formula_cell(src_row, column, is_header=is_hdr)

    def _insert_row_below(self, display_row: int):
        if not self._current or self._current.get('content_type') != 'workbook_sheet':
            return
        src_row = self._source_row_index(display_row) if display_row >= 0 else len(self._all_workbook_rows) - 1
        updated = copy.deepcopy(self._current)
        rows = updated.get('rows') or []
        col_count = max(int(updated.get('column_count') or 0), max((len(r) for r in rows[:50]), default=1))
        insert_pos = min(len(rows), max(0, src_row + 1))
        rows.insert(insert_pos, [''] * col_count)
        updated['rows'] = rows
        updated['row_count'] = len(rows)
        hdr = workbook_header_row_index(updated)
        if hdr is not None and insert_pos <= hdr:
            updated['header_row_index'] = hdr + 1
        v_scroll = self.table_view.verticalScrollBar().value()
        self._persist_updated_entry(updated, reload_detail=False, refresh_list=False)
        self._all_workbook_rows = plaintext_workbook_rows(updated)
        self._rebuild_workbook_view(reset_page=False)
        self.table_view.verticalScrollBar().setValue(v_scroll)
        self.table_status.setText(f'✓ 已在第 {insert_pos + 1} 行插入空白行')

    def _delete_table_row(self, display_row: int):
        if not self._current or self._current.get('content_type') != 'workbook_sheet' or display_row < 0:
            return
        src_row = self._source_row_index(display_row)
        if not confirm_action(self, '删除表格行', f'确定删除第 {src_row + 1} 行吗？', '确认删除'):
            return
        updated = copy.deepcopy(self._current)
        rows = updated.get('rows') or []
        if not (0 <= src_row < len(rows)):
            return
        rows.pop(src_row)
        updated['rows'] = rows
        updated['row_count'] = len(rows)
        hdr = workbook_header_row_index(updated)
        if hdr is not None:
            if src_row < hdr:
                updated['header_row_index'] = max(0, hdr - 1)
            elif src_row == hdr:
                updated['header_row_index'] = 0 if rows else -1
        v_scroll = self.table_view.verticalScrollBar().value()
        self._persist_updated_entry(updated, reload_detail=False, refresh_list=False)
        self._all_workbook_rows = plaintext_workbook_rows(updated)
        self._rebuild_workbook_view(reset_page=False)
        self.table_view.verticalScrollBar().setValue(v_scroll)
        self.table_status.setText(f'✓ 已删除第 {src_row + 1} 行')

    # ── Table Context Menus (Cells & Column Headers) ─────────────────────

    def _show_table_context_menu(self, pos: QPoint):
        if not self._current or self._current.get('content_type') != 'workbook_sheet':
            return
        index = self.table_view.indexAt(pos)
        row, col = index.row(), index.column()
        if row >= 0 and col >= 0:
            if not self.table_view.selectionModel().isSelected(index):
                self.table_view.setCurrentCell(row, col)
        else:
            row, col = self.table_view.currentRow(), self.table_view.currentColumn()
        if row < 0 or col < 0:
            return

        src_row = self._source_row_index(row)
        cell_val = self._source_cell(row, col)
        selected_count = len(self.table_view.selectedIndexes())
        h_item = self.table_view.horizontalHeaderItem(col)
        col_label = h_item.text() if h_item else self._column_name(col)
        eid = self._current.get('id')
        has_hidden = bool(self._hidden_rows.get(eid) or self._hidden_columns.get(eid))

        menu = QMenu(self)
        menu.addAction('复制单元格（双击）', lambda: self._copy_table_cell(row, col))
        if selected_count > 1:
            menu.addAction(f'复制选中区域 ({selected_count} 格 · Ctrl+C)', self._copy_selected_cells)
        menu.addAction('复制整行', lambda: self._copy_row_at(row))
        menu.addSeparator()

        menu.addAction('编辑单元格 (F2)', self._edit_table_cell)
        if cell_val.strip():
            short_v = cell_val.strip().replace('\n', ' ')
            if len(short_v) > 20:
                short_v = short_v[:19] + '…'
            menu.addAction(
                f'按此值筛选当前列：“{short_v}”',
                lambda: self._append_filter_rule(col, col_label, cell_val.strip()),
            )
        menu.addSeparator()

        menu.addAction(f'将第 {src_row + 1} 行设为表头', lambda: self._set_workbook_header_row(src_row))
        if workbook_header_row_index(self._current) is not None:
            menu.addAction('设为无表头（展示全部原始行）', lambda: self._set_workbook_header_row(-1))
        menu.addSeparator()

        menu.addAction('在下方插入空白行', lambda: self._insert_row_below(row))
        menu.addAction(f'删除第 {src_row + 1} 行', lambda: self._delete_table_row(row))
        menu.addSeparator()

        menu.addAction('隐藏选中行', self._hide_selected_rows)
        menu.addAction(f'隐藏列「{col_label}」', lambda: self._toggle_column_visible(col, False))
        if has_hidden:
            menu.addAction('恢复全部隐藏行列', self._restore_hidden_table)

        menu.exec(self.table_view.viewport().mapToGlobal(pos))

    def _show_column_header_menu(self, pos: QPoint):
        if not self._current or self._current.get('content_type') != 'workbook_sheet':
            return
        hdr = self.table_view.horizontalHeader()
        col = hdr.logicalIndexAt(pos)
        if col < 0:
            return
        h_item = self.table_view.horizontalHeaderItem(col)
        col_label = h_item.text() if h_item else self._column_name(col)
        eid = self._current.get('id')
        menu = QMenu(self)
        hdr_idx = workbook_header_row_index(self._current)
        menu.addAction(f'复制整列 {self._column_name(col)} (Ctrl+C)', lambda: self._copy_entire_column(col))
        if hdr_idx is not None:
            menu.addAction('复制表头文案', lambda: self._copy_source_cell(hdr_idx, col))
            menu.addAction('编辑表头文案', lambda: self._edit_header_cell(col))
        menu.addSeparator()
        menu.addAction('按此列升序 ↑（数值/拼音，空值置底）', lambda: self._set_sheet_sort(col, 1))
        menu.addAction('按此列降序 ↓（数值/拼音，空值置底）', lambda: self._set_sheet_sort(col, -1))
        cur_sort = self._sort_by_sheet.get(eid, (-1, 0))
        if cur_sort[1] != 0:
            menu.addAction('恢复 Excel 原始行序', lambda: self._set_sheet_sort(-1, 0))
        menu.addSeparator()
        menu.addAction('按此列筛选…', lambda: self._focus_filter_for_column(col))
        menu.addAction(f'隐藏列「{col_label}」', lambda: self._toggle_column_visible(col, False))
        if self._hidden_columns.get(eid):
            menu.addAction('显示全部列', self._restore_hidden_table)
        menu.exec(hdr.mapToGlobal(pos))

    def _set_sheet_sort(self, col: int, direction: int):
        if not self._current:
            return
        self._sort_by_sheet[self._current.get('id')] = (col, direction)
        self._rebuild_workbook_view(reset_page=True, preserve_layout=True)
        if 0 <= col < self.table_view.columnCount():
            self._on_column_header_clicked(col, keep_sort_status=True)
        elif direction == 0:
            self.table_status.setText(f'显示 {len(self._filtered_source_rows):,} 行 · 已恢复原始行序')

    def _focus_filter_for_column(self, col: int):
        idx = self.filter_column.findData(col)
        if idx >= 0:
            self.filter_column.setCurrentIndex(idx)
        self.sheet_filter.setFocus()
        self.sheet_filter.selectAll()

    # ── Copy & Hide Helpers ──────────────────────────────────────────────

    def _source_row_index(self, display_row: int) -> int:
        if 0 <= display_row < len(self._workbook_row_map):
            return int(self._workbook_row_map[display_row])
        return int(display_row)

    def _source_cell(self, row: int, column: int) -> str:
        src_row = self._source_row_index(row)
        raw_rows = self._all_workbook_rows
        if 0 <= src_row < len(raw_rows) and 0 <= column < len(raw_rows[src_row]):
            val = raw_rows[src_row][column]
            return '' if val is None else str(val)
        return ''

    def _open_table_cell(self, row: int, column: int, *, sensitive_only: bool = False):
        if row < 0 or column < 0 or sensitive_only:
            return
        self._copy_table_cell(row, column)

    def _copy_table_cell(self, row: int, column: int):
        if 0 <= row < len(self._workbook_row_map) and 0 <= column < self.table_view.columnCount():
            value = self._source_cell(row, column)
            QApplication.clipboard().setText(value)
            preview = ' '.join(str(value or '').split())
            if len(preview) > 48:
                preview = preview[:47] + '…'
            cell_ref = f'{self._column_name(column)}{self._source_row_index(row) + 1}'
            toast = f'✓ 已复制 ({cell_ref})：{preview}' if preview else f'✓ 已复制空单元格 ({cell_ref})'
            QToolTip.showText(QCursor.pos(), toast, self.table_view)
            self.table_status.setText(toast)

    def _copy_selected_cells(self):
        if self._selected_header_col is not None and self._current and self._current.get('content_type') == 'workbook_sheet':
            self._copy_entire_column(self._selected_header_col)
            return
        indexes = self.table_view.selectedIndexes()
        if not indexes:
            self._copy_table_cell_action()
            return
        if len(indexes) == 1:
            self._copy_table_cell(indexes[0].row(), indexes[0].column())
            return
        visible_rows = sorted({idx.row() for idx in indexes if not self.table_view.isRowHidden(idx.row())})
        visible_cols = sorted({idx.column() for idx in indexes if not self.table_view.isColumnHidden(idx.column())})
        selected_set = {(idx.row(), idx.column()) for idx in indexes}
        lines = []
        for r in visible_rows:
            row_cells = [
                self._source_cell(r, c).replace('\r\n', ' ').replace('\n', ' ')
                if (r, c) in selected_set else ''
                for c in visible_cols
            ]
            lines.append('\t'.join(row_cells))
        QApplication.clipboard().setText('\n'.join(lines))
        toast = f'✓ 已复制选区（{len(visible_rows)} 行 × {len(visible_cols)} 列，可直接粘贴到 Excel）'
        QToolTip.showText(QCursor.pos(), toast, self.table_view)
        self.table_status.setText(toast)

    def _copy_table_cell_action(self):
        if self._formula_cell is not None:
            src_row, col = self._formula_cell
            self._copy_source_cell(src_row, col)
            return
        row = self.table_view.currentRow()
        col = self.table_view.currentColumn()
        if row < 0 or col < 0:
            show_info(self, '复制单元格', '请先选择一个单元格或表头。')
            return
        self._copy_table_cell(row, col)

    def _copy_row_at(self, display_row: int):
        if display_row < 0:
            show_info(self, '复制整行', '请先选择一行。')
            return
        cols = [c for c in range(self.table_view.columnCount()) if not self.table_view.isColumnHidden(c)]
        line = '\t'.join(self._source_cell(display_row, c).replace('\n', ' ') for c in cols)
        QApplication.clipboard().setText(line)
        toast = f'✓ 已复制第 {self._source_row_index(display_row) + 1} 行'
        QToolTip.showText(QCursor.pos(), toast, self.table_view)
        self.table_status.setText(toast)

    def _copy_current_row(self):
        self._copy_row_at(self.table_view.currentRow())

    def _visible_source_rows(self) -> list[int]:
        """返回当前筛选+排序后的全部源行号（含表头行），跨页完整返回！"""
        if not self._current or self._current.get('content_type') != 'workbook_sheet':
            return []
        hdr = workbook_header_row_index(self._current)
        rows = list(self._filtered_source_rows)
        if hdr is not None and hdr not in rows:
            rows.insert(0, hdr)
        return rows

    def _copy_visible_table(self):
        src_rows = self._visible_source_rows()
        cols = [c for c in range(self.table_view.columnCount()) if not self.table_view.isColumnHidden(c)]
        all_rows = self._all_workbook_rows
        text = '\n'.join(
            '\t'.join((str(all_rows[r][c]) if c < len(all_rows[r]) else '').replace('\n', ' ') for c in cols)
            for r in src_rows if 0 <= r < len(all_rows)
        )
        QApplication.clipboard().setText(text)
        self.table_status.setText(f'✓ 已复制当前筛选结果（{len(src_rows)} 行）')

    def _copy_all_table(self):
        all_rows = self._all_workbook_rows
        text = '\n'.join('\t'.join(str(v).replace('\n', ' ') for v in row) for row in all_rows)
        QApplication.clipboard().setText(text)
        self.table_status.setText(f'✓ 已复制整张工作表（{len(all_rows)} 行）')

    def _hide_selected_rows(self):
        if not self._current:
            return
        rows = {self._source_row_index(idx.row()) for idx in self.table_view.selectedIndexes()}
        if not rows and self.table_view.currentRow() >= 0:
            rows = {self._source_row_index(self.table_view.currentRow())}
        if not rows:
            return
        self._hidden_rows.setdefault(self._current.get('id'), set()).update(rows)
        self._rebuild_workbook_view(reset_page=False)

    def _restore_hidden_table(self):
        if not self._current:
            return
        eid = self._current.get('id')
        self._hidden_rows.pop(eid, None)
        self._hidden_columns.pop(eid, None)
        self._rebuild_workbook_view(reset_page=False)

    # ── Export, Word Mode, Import, Sync, Open Native, Update & Delete ────

    def _export_shows_masked(self, entry, row_indexes=None, column_indexes=None, text=''):
        if entry.get('content_type') == 'workbook_sheet':
            raw_rows = entry.get('rows') or []
            shown_rows = masked_workbook_rows(entry)
            indexes = range(len(shown_rows)) if row_indexes is None else row_indexes
            for index in indexes:
                shown = shown_rows[index] if index < len(shown_rows) else []
                raw = raw_rows[index] if index < len(raw_rows) else []
                for column, value in enumerate(shown):
                    if column_indexes is not None and column not in column_indexes:
                        continue
                    if value != WORKBOOK_MASK:
                        continue
                    raw_text = raw[column] if column < len(raw) else ''
                    if str(raw_text).strip() != WORKBOOK_MASK:
                        return True
            return False
        return bool(SENSITIVE_PATTERN.search(str(text or entry.get('content') or '')))

    def _confirm_unmasked_export(self, entry, target, **scope):
        if not self._export_shows_masked(entry, **scope):
            return True
        return confirm_action(
            self, f'导出 {target}',
            '导出文件将包含未打码的原始内容（如账号、密码、Token），请妥善保管。',
            '仍要导出',
        )

    def _export_table(self, visible_only: bool):
        if not self._current or self._current.get('content_type') != 'workbook_sheet':
            return
        from tools.dialog_paths import get_dialog_save_path, remember_dialog_path
        suffix = '当前筛选' if visible_only else '整表'
        suggested = f"{os.path.splitext(self._current.get('source', '学习资料'))[0]}_{self._current.get('sheet_name', 'Sheet')}_{suffix}.xlsx"
        start = get_dialog_save_path('personal_table_export', suggested)
        path, _ = get_save_file_name(
            self, f'导出{suffix}', start, 'Excel 工作簿 (*.xlsx)',
            language=getattr(self, 'language', 'zh'),
        )
        if not path:
            return
        remember_dialog_path('personal_table_export', path)
        if not path.lower().endswith('.xlsx'):
            path += '.xlsx'
        rows = self._visible_source_rows() if visible_only else None
        columns = [c for c in range(self.table_view.columnCount()) if not self.table_view.isColumnHidden(c)] if visible_only else None
        if not self._confirm_unmasked_export(self._current, 'Excel', row_indexes=rows, column_indexes=columns):
            return
        try:
            export_workbook_entry(self._current, path, rows, columns)
        except OSError as exc:
            show_warning(self, '导出 Excel', str(exc))
            return
        show_success(self, '导出 Excel', f'已导出：\n{path}')

    def _set_word_edit_mode(self, editing: bool):
        self._word_editing = bool(editing)
        self.word_view.setReadOnly(not self._word_editing)
        self.save_word_btn.setVisible(self._word_editing)
        self.word_mode_btn.setText('退出编辑' if self._word_editing else '进入编辑')
        self.word_status.setText(
            'Word 编辑模式 · 修改后点击「保存修改」写入本机资料库'
            if self._word_editing else
            'Word 阅读模式 · 已按原文顺序还原标题与表格'
        )

    def _toggle_word_edit_mode(self):
        if self._word_editing:
            # Reload clean saved version when leaving edit without saving
            self._set_word_edit_mode(False)
            if self._current:
                if self._current.get('document_html'):
                    self.word_view.setHtml(self._current.get('document_html'))
                else:
                    self.word_view.setPlainText(self._current.get('content', ''))
                self._run_in_doc_find()
        else:
            self._set_word_edit_mode(True)
            self.word_view.setFocus()

    def _save_word_document(self):
        if not self._current or self._current.get('content_type') != 'word_document':
            return
        updated = copy.deepcopy(self._current)
        updated['content'] = self.word_view.toPlainText().strip()
        updated['document_html'] = self.word_view.toHtml()
        self._persist_updated_entry(updated, reload_detail=False, refresh_list=True)
        self._set_word_edit_mode(False)
        show_success(self, 'Word 文档', 'Word 修改已保存到本机资料库。')

    def _export_word_document(self):
        if not self._current or self._current.get('content_type') != 'word_document':
            return
        from tools.dialog_paths import get_dialog_save_path, remember_dialog_path
        suggested = f"{os.path.splitext(self._current.get('source', '学习资料'))[0]}_编辑后.docx"
        start = get_dialog_save_path('personal_word_export', suggested)
        path, _ = get_save_file_name(
            self, '导出 Word 文档', start, 'Word 文档 (*.docx)',
            language=getattr(self, 'language', 'zh'),
        )
        if not path:
            return
        remember_dialog_path('personal_word_export', path)
        if not path.lower().endswith('.docx'):
            path += '.docx'
        entry = copy.deepcopy(self._current)
        entry['content'] = self.word_view.toPlainText()
        entry['document_html'] = self.word_view.toHtml()
        if not self._confirm_unmasked_export(self._current, 'Word', text=entry['content']):
            return
        try:
            export_word_entry(entry, path)
        except OSError as exc:
            show_warning(self, '导出 Word', str(exc))
            return
        show_success(self, '导出 Word', f'已导出：\n{path}')

    def _open_source_file(self):
        src_path = self._entry_source_path(self._current)
        if not src_path or not os.path.exists(src_path):
            if confirm_action(
                self, '原文件不存在',
                f'原文件已移动或删除：\n{src_path or "（未记录原路径）"}\n\n是否现在重新选择文件并更新？',
                '选择文件',
            ):
                self._update_entry_file()
            return
        try:
            if sys.platform.startswith('win'):
                os.startfile(src_path)  # type: ignore[attr-defined]
            else:
                QDesktopServices.openUrl(QUrl.fromLocalFile(src_path))
        except OSError as exc:
            show_warning(self, '打开原文件失败', str(exc))

    def _sync_from_source(self):
        if not self._current:
            return
        src_path = self._entry_source_path(self._current)
        if not src_path or not os.path.exists(src_path):
            if confirm_action(
                self, '重新选择文件',
                f'未找到原路径文件：\n{src_path or "（旧资料未记录路径）"}\n\n请重新定位文件以同步最新内容。',
                '选择文件',
            ):
                self._update_entry_file()
            return
        self._apply_update_from_path(src_path)

    def _append_entries(self, entries):
        existing = {entry_fingerprint(entry) for entry in self.all_entries()}
        unique = []
        for entry in entries:
            fingerprint = entry_fingerprint(entry)
            if fingerprint not in existing:
                unique.append(entry)
                existing.add(fingerprint)
        self._custom_entries.extend(unique)
        save_custom_entries(self._custom_entries)
        rebuild_search_index(self.all_entries())
        self.search_edit.clear()
        self.category_combo.setCurrentIndex(0)
        self._refresh()
        return len(unique), len(entries) - len(unique)

    def _paste_content(self):
        clipboard = QApplication.clipboard().text().strip()
        dialog = PasteKnowledgeDialog(clipboard, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        entries = organize_content(dialog.text(), source='直接粘贴')
        added, duplicates = self._append_entries(entries)
        show_success(
            self, '自动整理完成', f'已自动整理并新增 {added} 条内容。\n跳过重复内容 {duplicates} 条。'
        )

    def _import_documents(self):
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        if getattr(self, '_doc_import_worker', None) is not None and self._doc_import_worker.isRunning():
            show_info(self, '文档导入', '已有文档正在后台解析导入中，请稍候。')
            return
        start = get_dialog_start_dir('personal_doc_import')
        paths, _ = get_open_file_names(
            self, '选择要整理的文档', start,
            '支持的文档 (*.xlsx *.xlsm *.xls *.csv *.docx *.doc *.txt *.md *.log *.sql *.json *.xml *.yaml *.yml)',
            language=getattr(self, 'language', 'zh'),
        )
        if not paths:
            return
        remember_dialog_path('personal_doc_import', paths)

        class _DocImportWorker(QThread):
            finished_batch = pyqtSignal(list, list, list, list)

            def __init__(self, target_paths, parent=None):
                super().__init__(parent)
                self._paths = list(target_paths)

            def run(self):
                entries, errors, need_pwd = [], [], []
                for path in self._paths:
                    try:
                        entries.extend(extract_document_entries(path))
                    except PermissionError as exc:
                        if str(exc) == 'PASSWORD_REQUIRED':
                            need_pwd.append(path)
                        else:
                            errors.append(f'{os.path.basename(path)}：{exc}')
                    except (OSError, ValueError) as exc:
                        errors.append(f'{os.path.basename(path)}：{exc}')
                self.finished_batch.emit(self._paths, entries, errors, need_pwd)

        if getattr(self, '_import_loading', None) is None:
            from ui.aurora_progress import AuroraProgress
            self._import_loading = AuroraProgress(self)
        self._import_loading.start_busy(f'正在导入并解析 {len(paths)} 个文档…')
        worker = _DocImportWorker(paths, self)
        worker.finished_batch.connect(self._on_import_documents_done)
        self._doc_import_worker = worker
        worker.start()

    def _on_import_documents_done(self, paths, entries, errors, need_pwd):
        if getattr(self, '_import_loading', None) is not None:
            self._import_loading.finish('文档解析完成')
        entries = list(entries)
        errors = list(errors)
        for path in need_pwd:
            password, accepted = QInputDialog.getText(
                self, '工作簿密码', f'请输入 {os.path.basename(path)} 的打开密码：',
                QLineEdit.EchoMode.Password,
            )
            if not accepted:
                errors.append(f'{os.path.basename(path)}：已取消密码输入')
                continue
            try:
                entries.extend(extract_workbook_entries(path, password, source=os.path.basename(path)))
            except (OSError, ValueError) as password_error:
                errors.append(f'{os.path.basename(path)}：{password_error}')
        added, duplicates = self._append_entries(entries)
        message = f'已从 {len(paths) - len(errors)} 个文档新增 {added} 条，跳过重复 {duplicates} 条。'
        if errors:
            message += '\n\n未导入：\n' + '\n'.join(errors)
        show_success(self, '文档整理完成', message)

    def _show_entry_menu(self, point):
        item = self.entry_list.itemAt(point)
        if not item:
            return
        self.entry_list.setCurrentItem(item)
        grp = item.data(self._ROLE_GROUP)
        entry = grp['primary'] if isinstance(grp, dict) else item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(entry, dict):
            return
        from tools.list_pin import is_pinned, pin_action_label
        menu = QMenu(self)
        pinned = bool(grp['pinned']) if isinstance(grp, dict) else is_pinned(entry)
        pin_act = menu.addAction(pin_action_label(pinned, self.language))
        pin_act.triggered.connect(lambda _=False, e=entry, g=grp: self._toggle_entry_pin(e, g))
        src_path = self._entry_source_path(entry)
        if src_path and os.path.exists(src_path):
            menu.addAction('用本机程序打开原文件', self._open_source_file)
            menu.addAction('从原文件重新同步', self._sync_from_source)
        menu.addAction('编辑标题 / 分类 / 标签', self._edit_entry_meta)
        if not entry.get('builtin') or entry.get('builtin_source'):
            menu.addSeparator()
            if entry.get('content_type') == 'text_document':
                menu.addAction('编辑内容', self._edit_entry)
            menu.addAction('恢复内置原版' if entry.get('builtin_source') else '删除', self._delete_entry)
        menu.exec(self.entry_list.viewport().mapToGlobal(point))

    def _toggle_entry_pin(self, entry, group: dict | None = None):
        from tools.list_pin import is_pinned, set_namespace_pinned
        if not isinstance(entry, dict) or not entry.get('id'):
            return
        if isinstance(group, dict) and group.get('kind') == 'workbook_group' and group.get('sheets'):
            target_state = not bool(group.get('pinned'))
            for sheet in group['sheets']:
                if sheet.get('id'):
                    set_namespace_pinned('knowledge', sheet.get('id'), target_state)
        else:
            set_namespace_pinned('knowledge', entry.get('id'), not is_pinned(entry))
        self._refresh()

    def _add_entry(self):
        dialog = KnowledgeEditDialog(parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        values = dialog.values()
        entry = organize_content(values['content'], source='手工新增')[0]
        entry.update(values)
        self._append_entries([entry])

    def _persist_updated_entry(self, updated, *, reload_detail=False, refresh_list=True):
        updated = copy.deepcopy(updated)
        was_builtin = bool(updated.get('builtin') or updated.get('builtin_source'))
        if updated.get('builtin'):
            updated['base_seed_id'] = updated.get('id')
        updated['builtin'] = False
        updated['builtin_source'] = was_builtin
        updated['updated_at'] = datetime.datetime.now().isoformat(timespec='seconds')
        key = updated.get('base_seed_id') or updated.get('id')
        self._custom_entries = [
            entry for entry in self._custom_entries
            if (entry.get('base_seed_id') or entry.get('id')) != key
        ]
        self._custom_entries.append(updated)
        self._current = updated
        save_custom_entries(self._custom_entries)
        update_entry_index(updated)
        if refresh_list:
            self._refresh(preserve_detail=not reload_detail)
        if reload_detail and self._current and self._current.get('id') == updated.get('id'):
            self._show_entry_detail(updated)

    def _edit_entry(self):
        if not self._current:
            return
        if self._current.get('content_type') == 'word_document':
            self._set_word_edit_mode(True)
            return
        if self._current.get('content_type') == 'workbook_sheet':
            self._edit_entry_meta()
            return
        dialog = KnowledgeEditDialog(self._current, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        updated = copy.deepcopy(self._current)
        updated.update(dialog.values())
        self._persist_updated_entry(updated, reload_detail=True)

    def _edit_entry_meta(self):
        if not self._current:
            return
        dialog = KnowledgeEditDialog(self._current, self, meta_only=True)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        updated = copy.deepcopy(self._current)
        updated.update(dialog.values())
        self._persist_updated_entry(updated, reload_detail=False, refresh_list=True)
        self.title_label.setText(updated.get('title', '未命名'))
        self.category_badge.setText(CATEGORIES.get(updated.get('category'), CATEGORIES['other']))

    def _workbook_entries_with_password(self, path):
        ext = os.path.splitext(path)[1].lower()
        if ext in ('.xls', '.csv'):
            return extract_document_entries(path)
        try:
            return extract_workbook_entries(path, source=os.path.basename(path))
        except PermissionError as exc:
            if str(exc) != 'PASSWORD_REQUIRED':
                raise
            password, accepted = QInputDialog.getText(
                self, '工作簿密码', f'请输入 {os.path.basename(path)} 的打开密码：',
                QLineEdit.EchoMode.Password,
            )
            if not accepted:
                return []
            return extract_workbook_entries(path, password, source=os.path.basename(path))

    def _update_entry_file(self):
        if not self._current:
            return
        is_table = self._current.get('content_type') == 'workbook_sheet'
        file_filter = (
            '表格文件 (*.xlsx *.xlsm *.xls *.csv)'
            if is_table else
            '文档 (*.docx *.doc *.txt *.md *.log *.sql *.json *.xml *.yaml *.yml)'
        )
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        start = get_dialog_start_dir('personal_doc_update')
        path, _ = get_open_file_name(
            self, '选择更新后的文件', start, file_filter,
            language=getattr(self, 'language', 'zh'),
        )
        if not path:
            return
        remember_dialog_path('personal_doc_update', path)
        self._apply_update_from_path(path)

    def _apply_update_from_path(self, path: str):
        if not self._current:
            return
        is_table = self._current.get('content_type') == 'workbook_sheet'
        abs_path = os.path.abspath(path)
        try:
            if is_table:
                candidates = self._workbook_entries_with_password(path)
                if not candidates:
                    return
                # Whole-workbook sync: refresh every sheet in the current workbook group!
                gkey = workbook_group(self._current)
                existing_group_sheets = [
                    e for e in self.all_entries()
                    if e.get('content_type') == 'workbook_sheet' and workbook_group(e) == gkey
                ]
                existing_by_name = {str(e.get('sheet_name') or ''): e for e in existing_group_sheets}
                anchor_created = self._current.get('created_at') or datetime.datetime.now().isoformat(timespec='seconds')
                anchor_source = os.path.basename(path)
                now_ts = datetime.datetime.now().isoformat(timespec='seconds')

                # Remove old custom sheets of this group (except keeping seed overrides properly)
                old_keys = {(e.get('base_seed_id') or e.get('id')) for e in existing_group_sheets}
                self._custom_entries = [
                    e for e in self._custom_entries
                    if (e.get('base_seed_id') or e.get('id')) not in old_keys
                ]

                refreshed_sheets: list[dict] = []
                for cand in candidates:
                    sname = str(cand.get('sheet_name') or '')
                    prev = existing_by_name.get(sname)
                    sheet_entry = copy.deepcopy(cand)
                    if prev:
                        sheet_entry['id'] = prev.get('id')
                        bseed = prev.get('base_seed_id') or (prev.get('id') if prev.get('builtin') else None)
                        if bseed:
                            sheet_entry['base_seed_id'] = bseed
                        sheet_entry['builtin_source'] = bool(prev.get('builtin') or prev.get('builtin_source'))
                        if 'header_row_index' in prev:
                            old_hdr = prev['header_row_index']
                            if old_hdr is not None and -1 <= int(old_hdr) < len(sheet_entry.get('rows') or []):
                                sheet_entry['header_row_index'] = int(old_hdr)
                    sheet_entry['builtin'] = False
                    sheet_entry['source'] = anchor_source
                    sheet_entry['source_path'] = abs_path
                    sheet_entry['created_at'] = anchor_created
                    sheet_entry['updated_at'] = now_ts
                    refreshed_sheets.append(sheet_entry)

                self._custom_entries.extend(refreshed_sheets)
                save_custom_entries(self._custom_entries)
                rebuild_search_index(self.all_entries())
                cur_sname = str(self._current.get('sheet_name') or '')
                next_active = next(
                    (s for s in refreshed_sheets if str(s.get('sheet_name') or '') == cur_sname),
                    refreshed_sheets[0],
                )
                self._current = next_active
                self._refresh()
                self._show_entry_detail(next_active)
                show_success(
                    self, '更新工作簿',
                    f'已同步整本工作簿（共 {len(refreshed_sheets)} 个工作表）并保存到本机。',
                )
                return

            organized = extract_document_entries(path)
            if not organized:
                raise ValueError('文件中没有可更新的内容')
            replacement = organized[0]
        except (OSError, ValueError, PermissionError) as exc:
            show_warning(self, '更新资料', str(exc))
            return

        replacement['id'] = self._current.get('id')
        replacement['title'] = self._current.get('title', replacement.get('title'))
        replacement['base_seed_id'] = self._current.get('base_seed_id')
        replacement['builtin'] = self._current.get('builtin', False)
        replacement['builtin_source'] = self._current.get('builtin_source', False)
        replacement['source_path'] = abs_path
        self._persist_updated_entry(replacement, reload_detail=True)
        show_success(self, '更新资料', '当前资料已更新并保存到本机。')

    def _delete_entry(self):
        if not self._current or self._current.get('builtin'):
            return
        restore = bool(self._current.get('builtin_source'))
        is_multi_sheet = (
            not restore
            and self._current.get('content_type') == 'workbook_sheet'
            and len(self._sheet_entries) > 1
        )
        if is_multi_sheet:
            choice = self._ask_workbook_delete_scope()
            if choice == 'cancel':
                return
            if choice == 'workbook':
                targets = [s for s in self._sheet_entries if not s.get('builtin')]
                keys = {(s.get('base_seed_id') or s.get('id')) for s in targets}
                self._custom_entries = [
                    e for e in self._custom_entries
                    if (e.get('base_seed_id') or e.get('id')) not in keys
                ]
                for k in keys:
                    if k:
                        remove_entry_index(k)
                self._current = None
                save_custom_entries(self._custom_entries)
                self._refresh()
                return
            # Fall through to single-sheet delete
        else:
            prompt = (
                f"确定恢复“{self._current.get('title')}”的内置原版吗？"
                if restore else
                f"确定删除“{self._current.get('title')}”吗？"
            )
            if not confirm_action(
                self, '恢复内置资料' if restore else '删除内容', prompt,
                '确认恢复' if restore else '确认删除',
            ):
                return

        key = self._current.get('base_seed_id') or self._current.get('id')
        self._custom_entries = [
            entry for entry in self._custom_entries
            if (entry.get('base_seed_id') or entry.get('id')) != key
        ]
        self._current = None
        save_custom_entries(self._custom_entries)
        if key:
            remove_entry_index(key)
        self._refresh()

    def _ask_workbook_delete_scope(self) -> str:
        """Return 'sheet' | 'workbook' | 'cancel'."""
        dlg = QDialog(self)
        dlg.setWindowTitle('删除工作簿资料')
        clamp_dialog_geometry(dlg, 460, 170, min_width=400, min_height=150)
        layout = QVBoxLayout(dlg)
        wb_name = workbook_display_name(self._current)
        sh_name = str(self._current.get('sheet_name') or '当前表')
        msg = QLabel(
            f'工作簿「{wb_name}」包含 {len(self._sheet_entries)} 个工作表。\n'
            f'请选择仅删除当前工作表「{sh_name}」，还是删除整本工作簿？'
        )
        msg.setWordWrap(True)
        layout.addWidget(msg)
        row = QHBoxLayout()
        row.addStretch(1)
        cancel_btn = QPushButton('取消', dlg)
        apply_button(cancel_btn, 'secondary', compact=True)
        sheet_btn = QPushButton('仅删当前工作表', dlg)
        apply_button(sheet_btn, 'secondary', compact=True)
        wb_btn = QPushButton('删除整本工作簿', dlg)
        apply_button(wb_btn, 'danger', compact=True)
        row.addWidget(cancel_btn)
        row.addWidget(sheet_btn)
        row.addWidget(wb_btn)
        layout.addLayout(row)

        result = {'choice': 'cancel'}
        cancel_btn.clicked.connect(dlg.reject)

        def _pick(val: str):
            result['choice'] = val
            dlg.accept()

        sheet_btn.clicked.connect(lambda: _pick('sheet'))
        wb_btn.clicked.connect(lambda: _pick('workbook'))
        dlg.exec()
        dlg.deleteLater()
        return result['choice']

    def _copy_entry(self):
        if not self._current:
            return
        if self._current.get('content_type') == 'workbook_sheet':
            self._copy_all_table()
            return
        content = self.word_view.toPlainText() if self._current.get('content_type') == 'word_document' else str(self._current.get('content', ''))
        QApplication.clipboard().setText(content)
        QToolTip.showText(QCursor.pos(), '✓ 已复制内容到剪贴板', self.copy_btn)

    def _load_formula_cell(self, src_row: int, col: int, *, is_header: bool = False):
        """Load any source cell (including header row cells) into the top preview/edit bar."""
        raw_rows = self._all_workbook_rows
        val = (
            str(raw_rows[src_row][col])
            if (0 <= src_row < len(raw_rows) and 0 <= col < len(raw_rows[src_row]))
            else ''
        )
        ref = f'{self._column_name(col)}{src_row + 1}'
        if is_header:
            self.cell_ref_badge.setText(f'{ref} · 表头')
        else:
            h_item = self.table_view.horizontalHeaderItem(col)
            col_title = h_item.text() if h_item else self._column_name(col)
            short_col = col_title.split(' · ', 1)[1] if ' · ' in col_title else ''
            if len(short_col) > 10:
                short_col = short_col[:9] + '…'
            self.cell_ref_badge.setText(f'{ref} · {short_col}' if short_col else ref)
        self._formula_cell = (src_row, col)
        self._formula_multiline = '\n' in val
        self._formula_dirty = False
        self.cell_formula_edit.blockSignals(True)
        if self._formula_multiline:
            self.cell_formula_edit.setText(val.replace('\r\n', '\n').replace('\n', ' ↵ '))
            self.cell_formula_edit.setReadOnly(True)
            self.cell_formula_edit.setToolTip(val + '\n\n（含换行内容，请点右侧「多行编辑」或按 F2 修改）')
        else:
            self.cell_formula_edit.setText(val)
            self.cell_formula_edit.setReadOnly(False)
            self.cell_formula_edit.setToolTip(val)
        self.cell_formula_edit.setCursorPosition(0)
        self.cell_formula_edit.blockSignals(False)
        self.formula_save_btn.setEnabled(False)

    def _on_column_header_clicked(self, column: int, *, keep_sort_status: bool = False):
        """单击列头：选中整列并在预览栏展示表头内容（不再误触发排序）。"""
        if not self._current or self._current.get('content_type') != 'workbook_sheet':
            return
        if not (0 <= column < self.table_view.columnCount()):
            return
        self.table_view.selectColumn(column)
        self.table_view.setFocus()
        self._selected_header_col = column
        hdr_idx = workbook_header_row_index(self._current)
        letter = self._column_name(column)
        sort_note = self._current_sort_summary(self._current)
        if hdr_idx is not None and 0 <= hdr_idx < len(self._all_workbook_rows):
            self._load_formula_cell(hdr_idx, column, is_header=True)
            hdr_text = (
                str(self._all_workbook_rows[hdr_idx][column]).strip()
                if column < len(self._all_workbook_rows[hdr_idx]) else ''
            )
            label_part = f'（表头：{hdr_text}）' if hdr_text else ''
            if keep_sort_status and sort_note:
                self.table_status.setText(f'显示 {len(self._filtered_source_rows):,} 行 · {sort_note}')
            else:
                suffix = f' · {sort_note}' if sort_note else ' · Ctrl+C 复制整列，右键或点「排序」排序'
                self.table_status.setText(f'已选中整列 {letter}{label_part}{suffix}')
        elif self._workbook_row_map:
            self._load_formula_cell(self._workbook_row_map[0], column, is_header=False)
            if keep_sort_status and sort_note:
                self.table_status.setText(f'显示 {len(self._filtered_source_rows):,} 行 · {sort_note}')
            else:
                suffix = f' · {sort_note}' if sort_note else ' · Ctrl+C 复制整列，右键或点「排序」排序'
                self.table_status.setText(f'已选中整列 {letter}{suffix}')

    def _copy_source_cell(self, src_row: int, col: int):
        raw_rows = self._all_workbook_rows
        value = (
            str(raw_rows[src_row][col])
            if (0 <= src_row < len(raw_rows) and 0 <= col < len(raw_rows[src_row]))
            else ''
        )
        QApplication.clipboard().setText(value)
        preview = ' '.join(value.split())
        if len(preview) > 48:
            preview = preview[:47] + '…'
        cell_ref = f'{self._column_name(col)}{src_row + 1}'
        toast = f'✓ 已复制 ({cell_ref})：{preview}' if preview else f'✓ 已复制空单元格 ({cell_ref})'
        QToolTip.showText(QCursor.pos(), toast, self.table_view)
        self.table_status.setText(toast)

    def _copy_entire_column(self, col: int):
        if not self._current or self._current.get('content_type') != 'workbook_sheet':
            return
        src_rows = self._visible_source_rows()
        all_rows = self._all_workbook_rows
        values = [
            (str(all_rows[r][col]) if col < len(all_rows[r]) else '').replace('\r\n', ' ').replace('\n', ' ')
            for r in src_rows if 0 <= r < len(all_rows)
        ]
        QApplication.clipboard().setText('\n'.join(values))
        letter = self._column_name(col)
        hdr_note = '含表头，' if workbook_header_row_index(self._current) is not None else ''
        toast = f'✓ 已复制整列 {letter}（{hdr_note}共 {len(values)} 行）'
        QToolTip.showText(QCursor.pos(), toast, self.table_view)
        self.table_status.setText(toast)

    def _edit_header_cell(self, col: int):
        if not self._current or self._current.get('content_type') != 'workbook_sheet':
            return
        hdr_idx = workbook_header_row_index(self._current)
        if hdr_idx is None:
            return
        self._on_column_header_clicked(col)
        self._edit_table_cell()

    def _on_table_cell_clicked(self, row: int, col: int):
        if row < 0 or col < 0 or not self._current or self._current.get('content_type') != 'workbook_sheet':
            return
        if self._selected_header_col is not None:
            self._selected_header_col = None
            self._load_formula_cell(self._source_row_index(row), col, is_header=False)

    def _column_display_label(self, entry: dict, col: int) -> str:
        letter = self._column_name(col)
        rows_all = self._all_workbook_rows
        hdr_idx = workbook_header_row_index(entry)
        title = ''
        if hdr_idx is not None and 0 <= hdr_idx < len(rows_all) and col < len(rows_all[hdr_idx]):
            title = str(rows_all[hdr_idx][col]).strip()
        return f'{letter} · {title}' if title else letter

    def _current_sort_summary(self, entry: dict | None) -> str:
        if not entry or entry.get('content_type') != 'workbook_sheet':
            return ''
        sort_col, sort_dir = self._sort_by_sheet.get(entry.get('id'), (-1, 0))
        if sort_col < 0 or sort_dir == 0:
            return ''
        col_label = self._column_display_label(entry, sort_col)
        arrow = '升序 ↑' if sort_dir > 0 else '降序 ↓'
        return f'已按「{col_label}」{arrow}（数值优先·中文拼音·空值置底）'

    def _sync_sort_button(self):
        if not hasattr(self, 'sort_menu_btn'):
            return
        entry = self._current
        if not entry or entry.get('content_type') != 'workbook_sheet':
            self.sort_menu_btn.setText('排序')
            self.sort_menu_btn.setProperty('activeSort', False)
        else:
            sort_col, sort_dir = self._sort_by_sheet.get(entry.get('id'), (-1, 0))
            if sort_col >= 0 and sort_dir != 0:
                arrow = '↑' if sort_dir > 0 else '↓'
                full_lbl = self._column_display_label(entry, sort_col)
                short_lbl = full_lbl.split(' · ', 1)[1] if ' · ' in full_lbl else full_lbl
                if len(short_lbl) > 6:
                    short_lbl = short_lbl[:5] + '…'
                self.sort_menu_btn.setText(f'排序：{short_lbl} {arrow}')
                self.sort_menu_btn.setToolTip(self._current_sort_summary(entry))
                self.sort_menu_btn.setProperty('activeSort', True)
            else:
                self.sort_menu_btn.setText('排序')
                self.sort_menu_btn.setToolTip('全表排序：数值优先、中文按拼音 A→Z、空值始终置底')
                self.sort_menu_btn.setProperty('activeSort', False)
        style = self.sort_menu_btn.style()
        if style is not None:
            style.unpolish(self.sort_menu_btn)
            style.polish(self.sort_menu_btn)
        try:
            from ui.field_metrics import fit_button_min_width
            fit_button_min_width(self.sort_menu_btn)
        except Exception:
            pass

    def _populate_sort_menu(self):
        self._sort_menu.clear()
        entry = self._current
        if not entry or entry.get('content_type') != 'workbook_sheet':
            return
        col_count = self.table_view.columnCount()
        if col_count <= 0:
            return
        cur_sort_col, cur_sort_dir = self._sort_by_sheet.get(entry.get('id'), (-1, 0))
        active_col = self._selected_header_col
        if active_col is None:
            c = self.table_view.currentColumn()
            active_col = c if 0 <= c < col_count else 0

        if 0 <= active_col < col_count:
            lbl = self._column_display_label(entry, active_col)
            asc_act = self._sort_menu.addAction(f'按当前列「{lbl}」升序 ↑')
            asc_act.setCheckable(True)
            asc_act.setChecked(cur_sort_col == active_col and cur_sort_dir > 0)
            asc_act.triggered.connect(lambda _c=False, c=active_col: self._set_sheet_sort(c, 1))

            desc_act = self._sort_menu.addAction(f'按当前列「{lbl}」降序 ↓')
            desc_act.setCheckable(True)
            desc_act.setChecked(cur_sort_col == active_col and cur_sort_dir < 0)
            desc_act.triggered.connect(lambda _c=False, c=active_col: self._set_sheet_sort(c, -1))

        if cur_sort_dir != 0:
            self._sort_menu.addSeparator()
            reset_act = self._sort_menu.addAction('恢复 Excel 原始行序')
            reset_act.triggered.connect(lambda _c=False: self._set_sheet_sort(-1, 0))

        self._sort_menu.addSeparator()
        by_col = self._sort_menu.addMenu('选择其他列排序')
        hidden_cols = self._hidden_columns.get(entry.get('id'), set())
        for col in range(min(col_count, 40)):
            if col in hidden_cols:
                continue
            clbl = self._column_display_label(entry, col)
            sub = by_col.addMenu(clbl)
            a1 = sub.addAction('升序 ↑')
            a1.setCheckable(True)
            a1.setChecked(cur_sort_col == col and cur_sort_dir > 0)
            a1.triggered.connect(lambda _c=False, c=col: self._set_sheet_sort(c, 1))
            a2 = sub.addAction('降序 ↓')
            a2.setCheckable(True)
            a2.setChecked(cur_sort_col == col and cur_sort_dir < 0)
            a2.triggered.connect(lambda _c=False, c=col: self._set_sheet_sort(c, -1))

        self._sort_menu.addSeparator()
        hint = self._sort_menu.addAction('规则：全表排序 · 数值优先 / 中文按拼音 / 空值置底')
        hint.setEnabled(False)
