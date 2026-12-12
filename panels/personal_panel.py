# -*- coding: utf-8 -*-
import datetime
import copy
import os

from PyQt6.QtCore import QDate, QEvent, QModelIndex, QStringListModel, QThread, QTime, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QBrush, QColor, QCursor
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QCompleter, QDateEdit, QDialog, QDialogButtonBox,
    QFormLayout, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMenu, QPlainTextEdit, QPushButton,
    QInputDialog, QHeaderView, QToolTip,
    QScrollArea, QSizePolicy, QSplitter, QStackedWidget, QTabBar, QTableView, QTableWidget, QTableWidgetItem, QTextEdit,
    QTimeEdit, QVBoxLayout, QWidget,
)
from ui.file_dialog import get_open_file_name, get_open_file_names, get_save_file_name

from tools.daily_reports import (
    REPORT_FIELDS, aggregate_period_report, days_in_month, fields_snapshot,
    group_dates_by_month, is_reminder_due, is_report_dirty, load_drafts,
    load_reminder_settings, load_reports, month_key, month_label,
    normalize_report, period_date_range, report_markdown, save_drafts,
    save_reminder_settings, save_reports, cleanup_day_assets,
)
from ui.confirm_dialog import confirm_action, show_info, show_success, show_warning
from ui.daily_rich_edit import DailyRichEdit
from ui.design_system import apply_button
from ui.dialog_buttons import clamp_dialog_geometry, localize_button_box
from ui.field_metrics import apply_caption, apply_form, size_combo, size_compact_button, size_date, size_line
from ui.date_picker import UnifiedDateEdit
from ui.motion import play_dialog_enter
from ui.splitter_prefs import install_splitter_prefs
from ui.table_utils import autofit_columns
from tools.personal_knowledge import (
    CATEGORIES, entry_fingerprint, export_word_entry, export_workbook_entry,
    extract_document_entries, extract_document_text, extract_workbook_entries,
    load_custom_entries, load_seed_entries, merge_knowledge_entries,
    masked_workbook_rows, organize_content, save_custom_entries,
    search_entries, workbook_group, WORKBOOK_MASK, SENSITIVE_PATTERN,
)
from tools.requirements import daily_template

_SUGGEST_PREFIXES = ('资料 · ', '内容 · ', '表格 · ')


class _KeepQueryCompleter(QCompleter):
    """联想下拉只用于跳转条目，不把展示前缀写回搜索框。"""

    def pathFromIndex(self, index):
        host = self.parent()
        query = str(getattr(host, '_suggestion_query', '') or '').strip()
        if query:
            return query
        widget = self.widget()
        if widget is not None:
            return widget.text()
        return super().pathFromIndex(index)

    def splitPath(self, _path):
        return ['']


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
        from ui.dialog_buttons import localize_button_box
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
    def __init__(self, entry=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle('编辑学习内容' if entry else '新增学习内容')
        clamp_dialog_geometry(self, 640, 520, min_width=540, min_height=400)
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
        layout.addWidget(self.content_edit, 1)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        from ui.dialog_buttons import localize_button_box
        localize_button_box(buttons, 'zh')
        buttons.accepted.connect(self._accept_checked)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def showEvent(self, event):
        super().showEvent(event)
        play_dialog_enter(self)

    def _accept_checked(self):
        if not self.title_edit.text().strip() or not self.content_edit.toPlainText().strip():
            show_warning(self, 'PengTools 私人版', '标题和内容不能为空。')
            return
        self.accept()

    def values(self):
        return {
            'title': self.title_edit.text().strip(),
            'category': self.category_combo.currentData(),
            'tags': self.tags_edit.text().strip(),
            'content': self.content_edit.toPlainText().strip(),
        }


class _WorkbookTable(QTableWidget):
    """Display row 1 in the header and pin column A over the scrolling body."""

    def __init__(self):
        super().__init__()
        self.frozen = QTableView(self)
        self.frozen.setModel(self.model())
        self.frozen.setSelectionModel(self.selectionModel())
        self.frozen.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.frozen.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.frozen.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.frozen.setAlternatingRowColors(True)
        self.frozen.setWordWrap(False)
        self.frozen.setFrameShape(QFrame.Shape.NoFrame)
        self.frozen.verticalHeader().hide()
        self.frozen.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.frozen.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        for view in (self, self.frozen):
            view.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.frozen.doubleClicked.connect(lambda index: self.cellDoubleClicked.emit(index.row(), index.column()))
        self.frozen.horizontalHeader().setSectionsClickable(True)
        self.frozen.horizontalHeader().sectionClicked.connect(self.horizontalHeader().sectionClicked.emit)
        self.frozen.horizontalHeader().sectionDoubleClicked.connect(self.horizontalHeader().sectionDoubleClicked.emit)
        self.frozen.horizontalHeader().sectionResized.connect(self._sync_first_column_width)
        self.horizontalScrollBar().valueChanged.connect(self.sync_frozen_geometry)
        self.verticalScrollBar().valueChanged.connect(self.frozen.verticalScrollBar().setValue)
        self.frozen.verticalScrollBar().valueChanged.connect(self.verticalScrollBar().setValue)
        self.horizontalHeader().sectionResized.connect(self.sync_frozen_geometry)
        self.horizontalHeader().geometriesChanged.connect(self.sync_frozen_geometry)
        self.verticalHeader().sectionMoved.connect(self._sync_row_order)
        self.verticalHeader().sectionResized.connect(self._sync_row_height)
        self.viewport().stackUnder(self.frozen)
        self.frozen.hide()

    def _sync_first_column_width(self, column, _old, width):
        if column == 0 and width > 0 and not self.isColumnHidden(0) and width != self.columnWidth(0):
            self.setColumnWidth(0, width)

    def _sync_row_order(self, row, _old, position):
        header = self.frozen.verticalHeader()
        if 0 <= header.visualIndex(row) < header.count():
            header.moveSection(header.visualIndex(row), position)

    def _sync_row_height(self, row, _old, height):
        self.frozen.setRowHidden(row, self.isRowHidden(row))
        if height:
            self.frozen.setRowHeight(row, height)

    def sync_frozen_geometry(self, *_args):
        enabled = bool(self.columnCount() and not self.isColumnHidden(0))
        self.frozen.setVisible(enabled)
        if enabled:
            rect = self.viewport().geometry()
            scrolled = self.horizontalScrollBar().value() > 0
            height = self.horizontalHeader().height() if scrolled else 0
            self.frozen.horizontalHeader().setVisible(scrolled)
            self.frozen.horizontalHeader().setFixedHeight(height)
            self.frozen.setColumnWidth(0, self.columnWidth(0))
            self.frozen.setGeometry(rect.x(), rect.y() - height,
                                    min(rect.width(), self.columnWidth(0)), rect.height() + height)
            self.frozen.raise_()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.sync_frozen_geometry()


class KnowledgeTab(QWidget):
    def __init__(self, language='zh'):
        super().__init__()
        self.language = language
        self._seed_entries = load_seed_entries()
        self._custom_entries = load_custom_entries()
        self._filtered = []
        self._current = None
        self._hidden_rows = {}
        self._hidden_columns = {}
        self._highlighted_cells = []
        self._workbook_rows = []
        self._sheet_entries = []
        self._sort_by_sheet = {}
        self._setup_ui()
        self.set_language(language)
        self._refresh()

    def _setup_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(16)
        actions = QHBoxLayout()
        self.search_edit = QLineEdit()
        self.search_edit.setObjectName('ops-search')
        size_line(self.search_edit, 'search')
        self.search_edit.setClearButtonEnabled(True)
        self._suggestion_model = QStringListModel(self)
        self._suggestion_targets = {}
        self._suggestion_query = ''
        self._completer = _KeepQueryCompleter(self._suggestion_model, self)
        self._completer.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        self._completer.setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self._completer.setMaxVisibleItems(10)
        self._completer.activated[str].connect(self._on_suggestion_activated)
        try:
            self._completer.activated[QModelIndex].connect(self._on_suggestion_activated)
        except TypeError:
            pass
        self.search_edit.setCompleter(self._completer)
        self.search_edit.textChanged.connect(self._on_search_changed)
        self._search_debounce = QTimer(self)
        self._search_debounce.setSingleShot(True)
        self._search_debounce.setInterval(220)
        self._search_debounce.timeout.connect(self._do_search)
        self.search_edit.setMinimumWidth(0)
        self.search_edit.setFixedHeight(28)
        self.category_combo = QComboBox()
        size_combo(self.category_combo, 'md')
        for key, label in CATEGORIES.items():
            self.category_combo.addItem(label, key)
        self.category_combo.currentIndexChanged.connect(self._on_category_changed)
        self.category_combo.setMinimumWidth(0)
        actions.addStretch(1)
        self.paste_btn = QPushButton('直接粘贴整理')
        self.paste_btn.setObjectName('btn-secondary')
        self.paste_btn.clicked.connect(self._paste_content)
        actions.addWidget(self.paste_btn)
        self.import_btn = QPushButton('导入文档')
        self.import_btn.clicked.connect(self._import_documents)
        actions.addWidget(self.import_btn)
        self.add_btn = QPushButton('新增一条')
        self.add_btn.clicked.connect(self._add_entry)
        actions.addWidget(self.add_btn)
        root.addLayout(actions)

        self.note = QLabel()
        self.note.setObjectName('ops-safety-note')
        self.note.setWordWrap(True)
        self.note.hide()  # 首次提示用 tooltip；不占常驻版面
        root.addWidget(self.note)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setHandleWidth(16)
        splitter.setProperty('prismGutter', True)
        self.learn_splitter = splitter
        splitter.setChildrenCollapsible(False)
        left = QFrame()
        left.setObjectName('ops-list-card')
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(12, 12, 12, 12)
        left_layout.setSpacing(8)
        left_layout.addWidget(self.search_edit)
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
        self.entry_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.entry_list.customContextMenuRequested.connect(self._show_entry_menu)
        self.entry_list.currentItemChanged.connect(self._show_entry)
        self.entry_list.itemDoubleClicked.connect(self._on_entry_double_clicked)
        left_layout.addWidget(self.entry_list)
        splitter.addWidget(left)

        right = QWidget()
        detail = QVBoxLayout(right)
        detail.setContentsMargins(0, 0, 0, 0)
        detail.setSpacing(16)
        title_row = QHBoxLayout()
        self.title_label = QLabel('请选择内容')
        self.title_label.setObjectName('ops-title')
        self.title_label.setWordWrap(True)
        title_row.addWidget(self.title_label, 1)
        self.category_badge = QLabel()
        self.category_badge.setObjectName('ops-category-badge')
        title_row.addWidget(self.category_badge)
        self.sensitive_badge = QLabel('含访问资料')
        self.sensitive_badge.setObjectName('private-sensitive-badge')
        title_row.addWidget(self.sensitive_badge)
        detail.addLayout(title_row)
        self.meta_label = QLabel()
        self.meta_label.setObjectName('small-label')
        detail.addWidget(self.meta_label)
        self.content_stack = QStackedWidget()
        self.content_view = QPlainTextEdit()
        self.content_view.setReadOnly(True)
        self.content_view.setObjectName('private-content')
        from ui.text_actions import install_text_actions
        install_text_actions(self.content_view, language=lambda: self.language,
                             edit_action=lambda: self.edit_btn.click() if self.edit_btn.isVisible() else None)
        self.content_stack.addWidget(self.content_view)
        table_page = QWidget()
        table_layout = QVBoxLayout(table_page)
        table_layout.setContentsMargins(0, 0, 0, 0)
        self.sheet_tabs = QTabBar()
        self.sheet_tabs.currentChanged.connect(self._choose_sheet)
        table_layout.addWidget(self.sheet_tabs)
        filter_row = QHBoxLayout()
        filter_row.setSpacing(6)
        self.filter_column = QComboBox()
        self.filter_column.setMinimumWidth(120)
        self.filter_column.currentIndexChanged.connect(self._apply_sheet_filter)
        self.sheet_filter = QLineEdit()
        self.sheet_filter.setPlaceholderText('筛选关键字（支持「列名:值」空格多列筛选，或点右侧「+ 加条件」组合）')
        self.sheet_filter.setClearButtonEnabled(True)
        self._sheet_filter_timer = QTimer(self)
        self._sheet_filter_timer.setSingleShot(True)
        self._sheet_filter_timer.setInterval(160)
        self._sheet_filter_timer.timeout.connect(self._apply_sheet_filter)
        self.sheet_filter.textChanged.connect(lambda *_: self._sheet_filter_timer.start())
        self.sheet_filter.returnPressed.connect(self._add_column_filter_rule)
        self._column_filter_rules: list[tuple[int, str, str]] = []  # (col_idx, col_label, keyword)
        self.add_filter_rule_btn = QPushButton('+ 加条件')
        self.add_filter_rule_btn.setToolTip('将当前列和关键字固定为一个筛选条件，继续添加更多列实现多列 AND 筛选')
        apply_button(self.add_filter_rule_btn, 'secondary', compact=True)
        self.add_filter_rule_btn.clicked.connect(self._add_column_filter_rule)
        self.clear_filters_btn = QPushButton('清空筛选')
        apply_button(self.clear_filters_btn, 'ghost', compact=True)
        self.clear_filters_btn.clicked.connect(self._clear_all_sheet_filters)
        self.clear_filters_btn.hide()
        filter_row.addWidget(self.filter_column, 0, Qt.AlignmentFlag.AlignVCenter)
        filter_row.addWidget(self.sheet_filter, 1, Qt.AlignmentFlag.AlignVCenter)
        filter_row.addWidget(self.add_filter_rule_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        filter_row.addWidget(self.clear_filters_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        table_layout.addLayout(filter_row)
        self._filter_chips_host = QWidget()
        self._filter_chips_layout = QHBoxLayout(self._filter_chips_host)
        self._filter_chips_layout.setContentsMargins(0, 2, 0, 2)
        self._filter_chips_layout.setSpacing(6)
        self._filter_chips_layout.addStretch(1)
        self._filter_chips_host.hide()
        table_layout.addWidget(self._filter_chips_host)
        self.table_status = QLabel()
        self.table_status.setObjectName('small-label')
        table_layout.addWidget(self.table_status)
        self.table_view = _WorkbookTable()
        self.table_view.setObjectName('private-workbook-table')
        self.table_view.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table_view.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table_view.setAlternatingRowColors(True)
        self.table_view.setWordWrap(False)
        self.table_view.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table_view.horizontalHeader().setSectionsClickable(True)
        self.table_view.horizontalHeader().sectionClicked.connect(self._sort_sheet)
        self.table_view.horizontalHeader().sectionDoubleClicked.connect(lambda column: self._open_table_cell(0, column))
        try:
            from ui.design_system import apply_list_header
            apply_list_header(self.table_view.horizontalHeader())
        except Exception:
            pass
        self.table_view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.table_view.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table_view.setTextElideMode(Qt.TextElideMode.ElideRight)
        self._table_autofit = autofit_columns(self.table_view)
        self._table_autofit.watch_header(self.table_view.frozen.horizontalHeader())
        self.table_view.cellDoubleClicked.connect(self._open_table_cell)
        table_layout.addWidget(self.table_view, 1)
        # 复制 / 编辑 / 行列控制 / 分页 / 导出统一成单行紧凑操作条，所有按钮使用一致的 Prism 样式
        table_actions = QHBoxLayout()
        table_actions.setContentsMargins(0, 4, 0, 0)
        table_actions.setSpacing(8)
        self.copy_menu_btn = QPushButton('复制')
        apply_button(self.copy_menu_btn, 'secondary', compact=True)
        copy_menu = QMenu(self.copy_menu_btn)
        copy_menu.addAction('复制单元格', self._copy_table_cell_action)
        self.copy_row_btn = copy_menu.addAction('复制整行', self._copy_current_row)
        self.copy_visible_btn = copy_menu.addAction('复制当前展示', self._copy_visible_table)
        self.copy_all_btn = copy_menu.addAction('复制整表', self._copy_all_table)
        self.copy_menu_btn.setMenu(copy_menu)
        table_actions.addWidget(self.copy_menu_btn)
        self.edit_cell_btn = QPushButton('修改单元格')
        apply_button(self.edit_cell_btn, 'secondary', compact=True)
        self.edit_cell_btn.clicked.connect(self._edit_table_cell)
        table_actions.addWidget(self.edit_cell_btn)
        self.reveal_cell_btn = QPushButton('查看敏感单元格')
        apply_button(self.reveal_cell_btn, 'secondary', compact=True)
        self.reveal_cell_btn.clicked.connect(lambda: self._open_table_cell(
            self.table_view.currentRow(), self.table_view.currentColumn(), sensitive_only=True))
        self.reveal_cell_btn.setVisible(False)
        table_actions.addWidget(self.reveal_cell_btn)
        self.hide_rows_btn = QPushButton('隐藏选中行')
        self.hide_rows_btn.clicked.connect(self._hide_selected_rows)
        self.hide_column_btn = QPushButton('隐藏当前列')
        self.hide_column_btn.clicked.connect(self._hide_current_column)
        self.restore_table_btn = QPushButton('恢复全部行列')
        self.restore_table_btn.clicked.connect(self._restore_hidden_table)
        for button in (self.hide_rows_btn, self.hide_column_btn, self.restore_table_btn):
            apply_button(button, 'secondary', compact=True)
            table_actions.addWidget(button)
        self.page_prev_btn = QPushButton('上一页')
        apply_button(self.page_prev_btn, 'ghost', compact=True)
        self.page_prev_btn.clicked.connect(lambda: self._step_workbook_page(-1))
        self.page_next_btn = QPushButton('下一页')
        apply_button(self.page_next_btn, 'ghost', compact=True)
        self.page_next_btn.clicked.connect(lambda: self._step_workbook_page(1))
        self.page_info_label = QLabel('')
        self.page_info_label.setObjectName('small-label')
        for w in (self.page_prev_btn, self.page_info_label, self.page_next_btn):
            w.hide()
            table_actions.addWidget(w)
        table_actions.addStretch(1)
        self.export_menu_btn = QPushButton('导出')
        apply_button(self.export_menu_btn, 'secondary', compact=True)
        export_menu = QMenu(self.export_menu_btn)
        self.export_visible_btn = export_menu.addAction('导出当前展示', lambda: self._export_table(True))
        self.export_all_btn = export_menu.addAction('导出整表', lambda: self._export_table(False))
        self.export_menu_btn.setMenu(export_menu)
        table_actions.addWidget(self.export_menu_btn)
        table_layout.addLayout(table_actions)
        self.content_stack.addWidget(table_page)
        word_page = QWidget()
        word_layout = QVBoxLayout(word_page); word_layout.setContentsMargins(0, 0, 0, 0)
        self.word_status = QLabel('Word 编辑器：可直接修改内容，保存后写入本机资料库')
        self.word_status.setObjectName('small-label'); word_layout.addWidget(self.word_status)
        self.word_view = QTextEdit(); self.word_view.setAcceptRichText(True); word_layout.addWidget(self.word_view, 1)
        word_actions = QHBoxLayout(); word_actions.setSpacing(8); word_actions.addStretch()
        self.save_word_btn = QPushButton('保存 Word 修改')
        apply_button(self.save_word_btn, 'primary', compact=True)
        self.save_word_btn.clicked.connect(self._save_word_document)
        self.export_word_btn = QPushButton('导出 DOCX')
        apply_button(self.export_word_btn, 'secondary', compact=True)
        self.export_word_btn.clicked.connect(self._export_word_document)
        word_actions.addWidget(self.save_word_btn); word_actions.addWidget(self.export_word_btn); word_layout.addLayout(word_actions)
        self.content_stack.addWidget(word_page)
        detail.addWidget(self.content_stack, 1)
        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 2, 0, 0)
        action_row.setSpacing(8)
        action_row.addStretch()
        self.edit_btn = QPushButton('编辑')
        apply_button(self.edit_btn, 'secondary', compact=True)
        self.edit_btn.clicked.connect(self._edit_entry)
        action_row.addWidget(self.edit_btn)
        self.update_btn = QPushButton('更新文件')
        apply_button(self.update_btn, 'secondary', compact=True)
        self.update_btn.clicked.connect(self._update_entry_file)
        action_row.addWidget(self.update_btn)
        self.delete_btn = QPushButton('删除')
        apply_button(self.delete_btn, 'danger', compact=True)
        self.delete_btn.clicked.connect(self._delete_entry)
        action_row.addWidget(self.delete_btn)
        self.copy_btn = QPushButton('复制内容')
        apply_button(self.copy_btn, 'secondary', compact=True)
        self.copy_btn.clicked.connect(self._copy_entry)
        action_row.addWidget(self.copy_btn)
        detail.addLayout(action_row)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        install_splitter_prefs(
            splitter,
            defaults=[296, 744],
            defaults_for_extent=lambda extent: [296, max(380, extent - 296)],
            page_id='personal-knowledge',
            tab_id='list-detail-v2',
            min_sizes=[240, 380],
            accessible_name='个人资料列表/详情分隔',
        )
        root.addWidget(splitter, 1)

    def apply_layout_mode(self, mode, low_height=False):
        from ui.responsive import set_subtitle_visible
        set_subtitle_visible(getattr(self, 'page_subtitle', None), low_height)
        # The existing learning workspace stays side by side at supported widths.
        # Keep the user's dragged rail and the active document intact on resize.

    def set_language(self, language):
        self.language = language
        zh = language == 'zh'
        self.search_edit.setPlaceholderText('全文搜索：标题、正文、标签、来源……' if zh else 'Search title, content, tags and source…')
        self.note.setText(
            '懒人模式：整篇粘贴或一次选择多个文档，自动切段、命名和分类。私人数据只保存在本机；标记为访问资料的内容请勿外发。'
            if zh else
            'Lazy mode: paste everything or import multiple documents for automatic splitting and classification. Data stays local.'
        )

    def all_entries(self):
        return merge_knowledge_entries(self._seed_entries, self._custom_entries)

    def _on_search_changed(self, text):
        # 防抖：按键时只重启定时器，不立即搜索
        self._search_debounce.start()

    def _sanitize_search_query(self, text):
        """去掉误写入搜索框的「内容 · / 资料 · / 表格 ·」展示文案。"""
        raw = str(text or '').strip()
        if not raw:
            return ''
        if raw in self._suggestion_targets:
            return str(self._suggestion_query or '').strip()
        for prefix in _SUGGEST_PREFIXES:
            if raw.startswith(prefix):
                kept = str(self._suggestion_query or '').strip()
                if kept and not any(kept.startswith(mark) for mark in _SUGGEST_PREFIXES):
                    return kept
                rest = raw[len(prefix):]
                return rest.split(' · ', 1)[0].strip()
        return raw

    def _do_search(self):
        text = self._sanitize_search_query(self.search_edit.text())
        if text != self.search_edit.text().strip():
            self.search_edit.blockSignals(True)
            self.search_edit.setText(text)
            self.search_edit.blockSignals(False)
        self._refresh()
        self._update_suggestions(text)

    def _on_category_changed(self, _index):
        self._refresh()
        self._update_suggestions(self.search_edit.text())

    def _on_suggestion_activated(self, value):
        if isinstance(value, QModelIndex):
            if not value.isValid():
                return
            label = str(value.data() or '')
        else:
            label = str(value or '')
        if label in self._suggestion_targets:
            self._activate_suggestion(label)

    def _update_suggestions(self, query):
        query = self._sanitize_search_query(query)
        if any(query.startswith(prefix) for prefix in _SUGGEST_PREFIXES):
            query = ''
        self._suggestion_query = query
        self._suggestion_targets = {}
        if not query:
            self._suggestion_model.setStringList([])
            return
        terms = [term.casefold() for term in query.split() if term]
        category = self.category_combo.currentData() or 'all'
        labels = []
        for entry in self.all_entries():
            if category != 'all' and entry.get('category') != category:
                continue
            entry_text = ' '.join(str(entry.get(key, '')) for key in ('title', 'tags', 'source', 'sheet_name')).casefold()
            if all(term in entry_text for term in terms):
                label = f"资料 · {entry.get('title', '未命名')}"
                labels.append(label)
                self._suggestion_targets[label] = (entry.get('id'), None)
            if entry.get('content_type') != 'workbook_sheet':
                content = str(entry.get('content', ''))
                if all(term in content.casefold() for term in terms):
                    line = next((line.strip() for line in content.splitlines() if all(term in line.casefold() for term in terms)), '')
                    label = f"内容 · {entry.get('title', '未命名')} · {line[:80]}"
                    labels.append(label)
                    self._suggestion_targets[label] = (entry.get('id'), None)
            else:
                from tools.personal_knowledge import row_matches_query
                for row_index, row in enumerate(self._display_workbook_rows(entry)):
                    if not row_matches_query(row, query):
                        continue
                    row_text = '  '.join(str(value) for value in row if str(value).strip())
                    label = f"表格 · {entry.get('sheet_name', '')} · 第 {row_index + 1} 行 · {row_text[:90]}"
                    labels.append(label)
                    self._suggestion_targets[label] = (entry.get('id'), row_index)
                    if len(labels) >= 12:
                        break
            if len(labels) >= 12:
                break
        labels = list(dict.fromkeys(labels))[:12]
        self._suggestion_model.setStringList(labels)
        if labels and self.search_edit.hasFocus():
            self._completer.setCompletionPrefix('')
            self._completer.complete()

    def _activate_suggestion(self, label):
        target = self._suggestion_targets.get(label)
        if not target:
            return
        query = str(self._suggestion_query or '').strip()
        if hasattr(self, '_search_debounce'):
            self._search_debounce.stop()
        if self.search_edit.text() != query:
            self.search_edit.blockSignals(True)
            self.search_edit.setText(query)
            self.search_edit.blockSignals(False)
        self._refresh()
        entry_id, row_index = target
        for index in range(self.entry_list.count()):
            item = self.entry_list.item(index)
            if item.data(Qt.ItemDataRole.UserRole).get('id') == entry_id:
                self.entry_list.setCurrentItem(item)
                if row_index is not None and not self.table_view.isRowHidden(row_index):
                    target_item = next(
                        (self.table_view.item(row_index, column) for column in range(self.table_view.columnCount())
                         if self.table_view.item(row_index, column)), None
                    )
                    if target_item:
                        self.table_view.setCurrentItem(target_item)
                        self.table_view.scrollToItem(target_item, QAbstractItemView.ScrollHint.PositionAtCenter)
                        self.table_view.clearSelection()
                break

    def _refresh(self, *_args):
        if not hasattr(self, 'entry_list'):
            return
        current_id = self._current.get('id') if self._current else None
        self._filtered = search_entries(
            self.all_entries(),
            self._sanitize_search_query(self.search_edit.text()),
            self.category_combo.currentData() or 'all',
        )
        self.entry_list.blockSignals(True)
        self.entry_list.clear()
        selected_item = None
        from tools.list_pin import decorate_title, is_pinned
        query = self.search_edit.text().strip()
        first_hit = None
        for entry in self._filtered:
            category = CATEGORIES.get(entry.get('category'), CATEGORIES['other'])
            source = '已更新' if entry.get('builtin_source') else ('内置' if entry.get('builtin') else '我的')
            file_type = entry.get('file_type') or ('EXCEL' if entry.get('content_type') == 'workbook_sheet' else 'TXT')
            raw_title = entry.get('title', '未命名')
            title = decorate_title(raw_title, is_pinned(entry))
            pin_tag = ' · 置顶' if is_pinned(entry) else ''
            # 搜索仅过滤：列表文案与未搜索时一致
            meta = f'{file_type} · {category} · {source}{pin_tag}'
            item = QListWidgetItem(f'{title}\n{meta}')
            if entry.get('content_type') == 'workbook_sheet':
                tooltip = f"Excel 工作表：{entry.get('sheet_name', '')}\n{entry.get('row_count', 0)} 行 × {entry.get('column_count', 0)} 列"
            else:
                tooltip = entry.get('content', '')[:800]
            if is_pinned(entry):
                tooltip = '【已置顶】\n' + (tooltip or '')
            item.setToolTip(tooltip)
            item.setData(Qt.ItemDataRole.UserRole, entry)
            self.entry_list.addItem(item)
            if query and first_hit is None:
                first_hit = item
            if entry.get('id') == current_id:
                selected_item = item
        self.result_count.setText(f'{len(self._filtered)} 条')
        if self.entry_list.count():
            pick = first_hit if query else (selected_item or self.entry_list.item(0))
            selected_item = pick
            self.entry_list.setCurrentItem(selected_item)
        self.entry_list.blockSignals(False)
        if selected_item:
            selected = selected_item.data(Qt.ItemDataRole.UserRole)
            if self._current and selected.get('id') == self._current.get('id'):
                if selected.get('content_type') == 'workbook_sheet':
                    self._filter_workbook_rows(selected)
                else:
                    self._highlight_entry_content(selected)
            else:
                self._show_entry(selected_item)
        else:
            self._show_entry(None)

    def _show_entry(self, current, _previous=None):
        entry = current.data(Qt.ItemDataRole.UserRole) if current else None
        self._show_entry_detail(entry)

    def _on_entry_double_clicked(self, item):
        entry = item.data(Qt.ItemDataRole.UserRole) if item else None
        if not isinstance(entry, dict):
            return
        title = str(entry.get('title') or '未命名')
        if entry.get('content_type') == 'workbook_sheet':
            QToolTip.showText(QCursor.pos(), f'已打开「{title}」，双击右侧任意单元格即可复制内容', self.entry_list)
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

    def _show_entry_detail(self, entry):
        same_sheet = entry and self._current and entry.get('id') == self._current.get('id')
        self._current = entry
        if not self._current:
            self.title_label.setText('没有匹配内容')
            self.category_badge.clear()
            self.sensitive_badge.hide()
            self.meta_label.clear()
            self.content_view.clear()
            self.table_view.clear()
            self.table_view.setColumnCount(0)
            self.table_view.sync_frozen_geometry()
            self.sheet_tabs.hide()
            self.table_status.clear()
            self.copy_btn.setEnabled(False)
            self.edit_btn.hide()
            self.update_btn.hide()
            self.delete_btn.hide()
            return
        entry = self._current
        self.title_label.setText(entry.get('title', '未命名'))
        self.category_badge.setText(CATEGORIES.get(entry.get('category'), CATEGORIES['other']))
        self.sensitive_badge.setVisible(bool(entry.get('sensitive')))
        is_table = entry.get('content_type') == 'workbook_sheet'
        is_word = entry.get('content_type') == 'word_document'
        if entry.get('builtin'):
            source_kind = '内置资料 · 可修改更新'
        elif entry.get('builtin_source'):
            source_kind = '内置资料 · 已本机更新'
        elif is_table:
            source_kind = '我的表格 · 可修改'
        else:
            source_kind = '我的内容 · 可编辑'
        sheet_meta = f"  ·  工作表：{entry.get('sheet_name')}" if is_table else ''
        self.meta_label.setText(f"{source_kind}  ·  来源：{entry.get('source', '手工新增')}{sheet_meta}  ·  {entry.get('updated_at', '')}")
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
            self._show_workbook(entry)
            self.content_stack.setCurrentIndex(1)
            self.copy_btn.setText('复制表格')
        elif is_word:
            if entry.get('document_html'):
                self.word_view.setHtml(entry.get('document_html'))
            else:
                self.word_view.setPlainText(entry.get('content', ''))
            self.content_stack.setCurrentIndex(2)
            self.copy_btn.setText('复制内容')
        else:
            self.content_view.setPlainText(entry.get('content', ''))
            self.content_stack.setCurrentIndex(0)
            self.copy_btn.setText('复制内容')
        self._highlight_entry_content(entry)
        self.copy_btn.setEnabled(True)
        self.copy_btn.setVisible(not is_table)
        self.edit_btn.setVisible(not is_table and not is_word)
        self.update_btn.setVisible(True)
        self.delete_btn.setVisible(not entry.get('builtin'))
        self.delete_btn.setText('恢复内置原版' if entry.get('builtin_source') else '删除')

    def _load_sheet_tabs(self, entry):
        self._sheet_entries = [candidate for candidate in self.all_entries()
                               if candidate.get('content_type') == 'workbook_sheet'
                               and workbook_group(candidate) == workbook_group(entry)]
        if not self._sheet_entries:
            self._sheet_entries = [entry]
        self.sheet_tabs.blockSignals(True)
        while self.sheet_tabs.count():
            self.sheet_tabs.removeTab(0)
        for index, sheet in enumerate(self._sheet_entries):
            self.sheet_tabs.addTab(sheet.get('sheet_name') or 'Sheet')
            if sheet.get('id') == entry.get('id'):
                self.sheet_tabs.setCurrentIndex(index)
        self.sheet_tabs.setVisible(len(self._sheet_entries) > 1)
        self.sheet_tabs.blockSignals(False)

    def _choose_sheet(self, index):
        if not 0 <= index < len(self._sheet_entries):
            return
        entry = self._sheet_entries[index]
        for row in range(self.entry_list.count()):
            item = self.entry_list.item(row)
            if item.data(Qt.ItemDataRole.UserRole).get('id') == entry.get('id'):
                self.entry_list.setCurrentItem(item)
                return
        self.entry_list.blockSignals(True)
        self.entry_list.setCurrentRow(-1)
        self.entry_list.blockSignals(False)
        self._show_entry_detail(entry)

    def _highlight_entry_content(self, entry):
        """详情区：按当前搜索词高亮并滚动到首个命中。"""
        query = self.search_edit.text().strip() if hasattr(self, 'search_edit') else ''
        from ui.search_highlight import apply_text_highlights, clear_text_highlights
        if entry and entry.get('content_type') == 'workbook_sheet':
            return
        if entry and entry.get('content_type') == 'word_document':
            if query:
                apply_text_highlights(self.word_view, query, select_first=True, take_focus=False)
            else:
                clear_text_highlights(self.word_view)
            return
        if query:
            n = apply_text_highlights(self.content_view, query, select_first=True, take_focus=False)
            if n and hasattr(self, 'meta_label'):
                base = self.meta_label.text()
                if '正文命中' not in base:
                    self.meta_label.setText(f'{base}  ·  正文命中 {n} 处')
        else:
            clear_text_highlights(self.content_view)

    @staticmethod
    def _column_name(index):
        value, result = index + 1, ''
        while value:
            value, remainder = divmod(value - 1, 26)
            result = chr(65 + remainder) + result
        return result

    _WORKBOOK_PAGE_SIZE = 1000

    @staticmethod
    def _display_workbook_rows(entry):
        """自我学习界面按用户确认的明文策略展示表头与单元格内容。"""
        rows = entry.get('rows') or []
        return [['' if value is None else str(value) for value in row] for row in rows]


    def _step_workbook_page(self, delta: int):
        if not self._current or self._current.get('content_type') != 'workbook_sheet':
            return
        total_data = max(0, len(getattr(self, '_all_workbook_rows', [])) - 1)
        total_pages = max(1, (total_data + self._WORKBOOK_PAGE_SIZE - 1) // self._WORKBOOK_PAGE_SIZE)
        next_page = max(0, min(total_pages - 1, int(getattr(self, '_workbook_page', 0)) + delta))
        if next_page != getattr(self, '_workbook_page', 0):
            self._workbook_page = next_page
            self._show_workbook(self._current, reset_page=False)

    def _show_workbook(self, entry, *, reset_page: bool = True):
        all_rows = self._all_workbook_rows = self._display_workbook_rows(entry)
        if reset_page or getattr(self, '_workbook_entry_id', None) != entry.get('id'):
            self._workbook_page = 0
            self._workbook_entry_id = entry.get('id')
        total_data = max(0, len(all_rows) - 1)
        page_size = self._WORKBOOK_PAGE_SIZE
        total_pages = max(1, (total_data + page_size - 1) // page_size)
        self._workbook_page = max(0, min(self._workbook_page, total_pages - 1))
        # BUG-013: 超大工作表按页渲染（每页最多 1000 行），避免全量创建数百万 QTableWidgetItem 冻结界面
        if total_pages > 1 and all_rows:
            start = 1 + self._workbook_page * page_size
            end = min(len(all_rows), start + page_size)
            rows = [all_rows[0], *all_rows[start:end]]
            self._workbook_row_map = [0, *range(start, end)]
        else:
            rows = all_rows
            self._workbook_row_map = list(range(len(rows)))
        self._workbook_rows = rows
        paginated = total_pages > 1
        if hasattr(self, 'page_prev_btn'):
            self.page_prev_btn.setVisible(paginated)
            self.page_next_btn.setVisible(paginated)
            self.page_info_label.setVisible(paginated)
            if paginated:
                self.page_prev_btn.setEnabled(self._workbook_page > 0)
                self.page_next_btn.setEnabled(self._workbook_page + 1 < total_pages)
                self.page_info_label.setText(f'第 {self._workbook_page + 1}/{total_pages} 页（共 {total_data:,} 行）')
        column_count = entry.get('column_count') or max((len(row) for row in rows), default=0)
        # clear() 会销毁单元格；不得保留上一轮高亮中的 QTableWidgetItem 引用。
        self._highlighted_cells = []
        self.table_view.setUpdatesEnabled(False)
        self.table_view.clear()
        self.table_view.setRowCount(len(rows))
        self.table_view.setColumnCount(column_count)
        self.filter_column.blockSignals(True)
        previous_column = self.filter_column.currentIndex()
        self.filter_column.clear()
        self.filter_column.addItem('全部列', -1)
        labels = []
        for column in range(column_count):
            letter = self._column_name(column)
            value = rows[0][column] if rows and column < len(rows[0]) else ''
            label = f'{letter} · {value}' if value else letter
            labels.append(label)
            self.filter_column.addItem(label, column)
        self.filter_column.setCurrentIndex(max(0, min(previous_column, column_count)))
        self.filter_column.blockSignals(False)
        self.table_view.setHorizontalHeaderLabels(labels)
        self.table_view.setVerticalHeaderLabels([str(src_idx + 1) for src_idx in self._workbook_row_map])
        from tools.personal_knowledge import workbook_context_header_rows
        header_rows = workbook_context_header_rows(entry)
        styles = entry.get('cell_styles', {})
        for row_index, row in enumerate(rows):
            src_row = self._workbook_row_map[row_index]
            padded = list(row[:column_count]) + [''] * max(0, column_count - len(row))
            for column_index, value in enumerate(padded):
                item = QTableWidgetItem('' if value is None else str(value))
                style = styles.get(f'{src_row},{column_index}', {})
                if style.get('bold') or src_row in header_rows:
                    font = item.font(); font.setBold(True); item.setFont(font)
                background = style.get('background')
                if background:
                    item.setBackground(QColor(background))
                elif src_row in header_rows:
                    try:
                        from ui.theme_manager import ThemeManager
                        item.setBackground(QColor(ThemeManager.instance().token('PRIMARY_SOFT')))
                    except Exception:
                        item.setBackground(QColor('#E8EEFF'))
                item.setToolTip(str(value))
                self.table_view.setItem(row_index, column_index, item)
        for column in range(column_count):
            self.table_view.setColumnHidden(column, column in self._hidden_columns.get(entry.get('id'), set()))
            self.table_view.frozen.setColumnHidden(column, column != 0)
        self._table_autofit.configure({}, scope=entry.get('id'))
        self._apply_sheet_order()
        self.table_view.setUpdatesEnabled(True)
        self._filter_workbook_rows(entry)
        self.table_view.sync_frozen_geometry()

    def refresh_theme(self):
        """重新绘制当前资料的主题相关刷色与搜索高亮。"""
        entry = self._current
        if not isinstance(entry, dict):
            return
        if entry.get('content_type') == 'workbook_sheet':
            self._show_workbook(entry)
        else:
            self._highlight_entry_content(entry)

    def _sort_sheet(self, column):
        key = self._current.get('id')
        previous, descending = self._sort_by_sheet.get(key, (-1, False))
        self._sort_by_sheet[key] = (column, not descending if previous == column else False)
        self._apply_sheet_order()

    def _apply_sheet_order(self):
        header = self.table_view.verticalHeader()
        sort_header = self.table_view.horizontalHeader()
        column, descending = self._sort_by_sheet.get(self._current.get('id'), (-1, False))
        order = list(range(1, len(self._workbook_rows)))
        sort_header.setSortIndicatorShown(0 <= column < self.table_view.columnCount())
        frozen_header = self.table_view.frozen.horizontalHeader()
        frozen_header.setSortIndicatorShown(column == 0)
        if 0 <= column < self.table_view.columnCount():
            direction = Qt.SortOrder.DescendingOrder if descending else Qt.SortOrder.AscendingOrder
            sort_header.setSortIndicator(column, direction)
            frozen_header.setSortIndicator(column, direction)
            def sort_key(row):
                values = self._workbook_rows[row]
                value = values[column] if column < len(values) else ''
                try:
                    number = float(value)
                except ValueError:
                    return 1, value.casefold()
                if float('-inf') < number < float('inf'):
                    return 0, number
                return 1, value.casefold()
            order.sort(key=sort_key, reverse=descending)
        for position, row in enumerate([0, *order] if self._workbook_rows else []):
            visual = header.visualIndex(row)
            if visual != position:
                header.moveSection(visual, position)

    def _add_column_filter_rule(self):
        kw = self.sheet_filter.text().strip()
        if not kw:
            return
        col_data = self.filter_column.currentData()
        col_idx = -1 if col_data is None else int(col_data)
        col_label = self.filter_column.currentText() or '全部列'
        rule = (col_idx, col_label, kw)
        if rule not in self._column_filter_rules:
            self._column_filter_rules.append(rule)
        self.sheet_filter.blockSignals(True)
        self.sheet_filter.clear()
        self.sheet_filter.blockSignals(False)
        self._rebuild_filter_chips()
        self._apply_sheet_filter()

    def _remove_column_filter_rule(self, index: int):
        if 0 <= index < len(self._column_filter_rules):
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
        """解析输入框条件：支持空格分隔的「列名:关键字」/「列字母:关键字」多列 AND 筛选。"""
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
        # 若任意 token 符合 列名:值 / 列名：值，按多列条件解析
        has_pair = any((':' in t or '：' in t) for t in tokens)
        if not has_pair:
            return [(default_col, text.casefold())]
        parsed: list[tuple[int, str]] = []
        for tok in tokens:
            sep = ':' if ':' in tok else ('：' if '：' in tok else '')
            if sep:
                left, right = tok.split(sep, 1)
                left_k = left.strip().casefold()
                val = right.strip().casefold()
                if not val:
                    continue
                if left_k in col_lookup:
                    parsed.append((col_lookup[left_k], val))
                else:
                    # 允许表头部分匹配
                    matched_col = next((i for name, i in col_lookup.items() if left_k and left_k in name), None)
                    parsed.append((default_col if matched_col is None else matched_col, val))
            else:
                parsed.append((default_col, tok.casefold()))
        return parsed

    def _apply_sheet_filter(self, *_args):
        if hasattr(self, 'clear_filters_btn'):
            self.clear_filters_btn.setVisible(bool(self._column_filter_rules) or bool(self.sheet_filter.text().strip()))
        if self._current and self._current.get('content_type') == 'workbook_sheet':
            self._filter_workbook_rows(self._current)

    def _filter_workbook_rows(self, entry):
        from tools.personal_knowledge import workbook_visible_row_indexes
        try:
            from ui.theme_manager import ThemeManager
            match_color = QColor(ThemeManager.instance().token('SEARCH_MATCH'))
        except Exception:
            match_color = QColor('#FFF19C')
        self.table_view.setUpdatesEnabled(False)
        self.table_view.frozen.setUpdatesEnabled(False)
        try:
            for item, background in self._highlighted_cells:
                item.setBackground(background)
            self._highlighted_cells = []
            rows = self._workbook_rows
            query = self._sanitize_search_query(self.search_edit.text()) if hasattr(self, 'search_edit') else ''
            visible = workbook_visible_row_indexes(entry, query, display_rows=rows)
            visible_set = None if visible is None else set(visible)
            manually_hidden = self._hidden_rows.get(entry.get('id'), set())
            filter_column = self.filter_column.currentData()
            default_col = -1 if filter_column is None else int(filter_column)
            header_row = rows[0] if rows else []
            conditions: list[tuple[int, str]] = [
                (col_idx, kw.casefold()) for col_idx, _label, kw in getattr(self, '_column_filter_rules', [])
            ]
            conditions.extend(self._parse_inline_sheet_filters(self.sheet_filter.text(), default_col, header_row))
            shown = 0
            terms = [term.casefold() for term in query.split() if term.strip()]
            first_match = None
            for row_index, row in enumerate(rows):
                matched_all = True
                for col_idx, needle in conditions:
                    cells = row if col_idx < 0 else row[col_idx:col_idx + 1]
                    if not any(needle in str(cell).casefold() for cell in cells):
                        matched_all = False
                        break
                row_visible = (row_index != 0 and row_index not in manually_hidden
                               and (visible_set is None or row_index in visible_set)
                               and matched_all)
                self.table_view.setRowHidden(row_index, not row_visible)
                self.table_view.frozen.setRowHidden(row_index, not row_visible)
                shown += bool(row_visible)
                if not terms or not row_visible:
                    continue
                row_text = ' '.join(str(value) for value in row).casefold()
                if not any(term in row_text for term in terms):
                    continue
                for column_index in range(min(len(row), self.table_view.columnCount())):
                    item = self.table_view.item(row_index, column_index)
                    if item and any(term in item.text().casefold() for term in terms):
                        self._highlighted_cells.append((item, QBrush(item.background())))
                        item.setBackground(match_color)
                        first_match = first_match or item
            if first_match:
                self.table_view.setCurrentItem(first_match)
                self.table_view.scrollToItem(first_match, QAbstractItemView.ScrollHint.PositionAtCenter)
                self.table_view.clearSelection()
            cond_note = f' · 已启用 {len(conditions)} 个筛选条件' if conditions else ''
            self.table_status.setText(f'显示 {shown} / {max(0, len(rows) - 1)} 行{cond_note}；双击复制单元格，点击表头排序')
        finally:
            self.table_view.setUpdatesEnabled(True)
            self.table_view.frozen.setUpdatesEnabled(True)
        self._table_autofit.schedule()

    def _open_table_cell(self, row, column, *, sensitive_only=False):
        if row < 0 or column < 0:
            return
        if self._projected_cell(row, column) != WORKBOOK_MASK:
            if not sensitive_only:
                self._copy_table_cell(row, column)
            return
        values = self._current['rows'][row]
        if column >= len(values):
            return
        dialog = QDialog(self)
        dialog.setWindowTitle('查看敏感单元格')
        layout = QVBoxLayout(dialog)
        label = QLabel(str(values[column]))
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        layout.addWidget(label)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.exec()
        label.clear()
        dialog.deleteLater()

    def _copy_table_cell(self, row, column):
        if 0 <= row < len(self._workbook_rows) and 0 <= column < self.table_view.columnCount():
            value = self._projected_cell(row, column)
            QApplication.clipboard().setText(value)
            preview = ' '.join(str(value or '').split())
            if len(preview) > 48:
                preview = preview[:47] + '…'
            cell_ref = f'{self._column_name(column)}{self._source_row_index(row) + 1}'
            toast_text = f'✓ 已复制 ({cell_ref})：{preview}' if preview else f'✓ 已复制空单元格 ({cell_ref})'
            QToolTip.showText(QCursor.pos(), toast_text, self.table_view)
            if hasattr(self, 'table_status'):
                self.table_status.setText(toast_text)

    def _projected_cell(self, row, column):
        if 0 <= row < len(self._workbook_rows) and 0 <= column < len(self._workbook_rows[row]):
            return self._workbook_rows[row][column]
        return ''

    def _copy_table_cell_action(self):
        row = self.table_view.currentRow()
        column = self.table_view.currentColumn()
        if row < 0 or column < 0:
            show_info(self, '复制单元格', '请先选择一个单元格。')
            return
        self._copy_table_cell(row, column)

    def _table_text(self, row_indexes, column_indexes):
        return '\n'.join('\t'.join(self._projected_cell(row, column) for column in column_indexes)
                         for row in row_indexes)

    def _copy_current_row(self):
        row = self.table_view.currentRow()
        if row < 0:
            show_info(self, '复制整行', '请先选择一行。')
            return
        QApplication.clipboard().setText(self._table_text([row], range(self.table_view.columnCount())))

    def _copy_visible_table(self):
        rows = self._visible_source_rows()
        columns = [column for column in range(self.table_view.columnCount()) if not self.table_view.isColumnHidden(column)]
        QApplication.clipboard().setText(self._table_text(rows, columns))

    def _copy_all_table(self):
        header = self.table_view.verticalHeader()
        rows = [header.logicalIndex(index) for index in range(header.count())]
        QApplication.clipboard().setText(self._table_text(rows, range(self.table_view.columnCount())))

    def _visible_source_rows(self):
        header = self.table_view.verticalHeader()
        rows = [header.logicalIndex(index) for index in range(header.count())]
        return [row for row in rows if row == 0 or not self.table_view.isRowHidden(row)]

    def _hide_selected_rows(self):
        if not self._current:
            return
        rows = {index.row() for index in self.table_view.selectionModel().selectedRows()}
        if not rows and self.table_view.currentRow() >= 0:
            rows = {self.table_view.currentRow()}
        self._hidden_rows.setdefault(self._current.get('id'), set()).update(rows)
        self._filter_workbook_rows(self._current)

    def _hide_current_column(self):
        if not self._current or self.table_view.currentColumn() < 0:
            return
        column = self.table_view.currentColumn()
        self._hidden_columns.setdefault(self._current.get('id'), set()).add(column)
        self.table_view.setColumnHidden(column, True)
        self.table_view.sync_frozen_geometry()
        self._table_autofit.schedule()

    def _restore_hidden_table(self):
        if not self._current:
            return
        self._hidden_rows.pop(self._current.get('id'), None)
        self._hidden_columns.pop(self._current.get('id'), None)
        for column in range(self.table_view.columnCount()):
            self.table_view.setColumnHidden(column, False)
        self._filter_workbook_rows(self._current)
        self.table_view.sync_frozen_geometry()

    def _source_row_index(self, display_row: int) -> int:
        row_map = getattr(self, '_workbook_row_map', None)
        if row_map and 0 <= display_row < len(row_map):
            return int(row_map[display_row])
        return int(display_row)

    def _source_cell(self, row, column):
        src_row = self._source_row_index(row)
        raw_rows = (self._current or {}).get('rows') or []
        if 0 <= src_row < len(raw_rows) and 0 <= column < len(raw_rows[src_row]):
            val = raw_rows[src_row][column]
            return '' if val is None else str(val)
        return ''

    def _edit_table_cell(self):
        if not self._current or self.table_view.currentRow() < 0 or self.table_view.currentColumn() < 0:
            show_info(self, '修改单元格', '请先选择要修改的单元格。')
            return
        row, column = self.table_view.currentRow(), self.table_view.currentColumn()
        src_row = self._source_row_index(row)
        old_value = self._source_cell(row, column)

        dialog = QDialog(self)
        dialog.setWindowTitle('修改单元格')
        dialog.resize(440, 220)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(f'{self._column_name(column)}{src_row + 1}：'))
        editor = QPlainTextEdit(dialog)
        editor.setPlainText(old_value)
        layout.addWidget(editor, 1)

        btn_row = QHBoxLayout()
        clear_btn = QPushButton('清空单元格', dialog)
        clear_btn.setProperty('actionRole', 'danger')
        cancel_btn = QPushButton('取消', dialog)
        save_btn = QPushButton('保存', dialog)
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
        if new_value == old_value:
            return
        updated = copy.deepcopy(self._current)
        source_row = updated['rows'][src_row]
        source_row.extend([''] * max(0, column + 1 - len(source_row)))
        source_row[column] = new_value
        self._persist_updated_entry(updated, reload_detail=True)

    def _export_shows_masked(self, entry, row_indexes=None, column_indexes=None, text=''):
        """导出内容是否会写界面上已打码的原文（表格按打码投影比对，文档按敏感词判断）。"""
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
            '导出文件将包含未打码的原始内容（如密码、Token），请妥善保管。',
            '仍要导出',
        )

    def _export_table(self, visible_only):
        if not self._current:
            return
        from tools.dialog_paths import get_dialog_save_path, remember_dialog_path
        suffix = '当前展示' if visible_only else '整表'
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
        columns = [column for column in range(self.table_view.columnCount()) if not self.table_view.isColumnHidden(column)] if visible_only else None
        if not self._confirm_unmasked_export(
                self._current, 'Excel', row_indexes=rows, column_indexes=columns):
            return
        try:
            export_workbook_entry(self._current, path, rows, columns)
        except OSError as exc:
            show_warning(self, '导出 Excel', str(exc)); return
        show_success(self, '导出 Excel', f'已导出：\n{path}')

    def _save_word_document(self):
        if not self._current or self._current.get('content_type') != 'word_document':
            return
        updated = copy.deepcopy(self._current)
        updated['content'] = self.word_view.toPlainText().strip()
        updated['document_html'] = self.word_view.toHtml()
        self._persist_updated_entry(updated)
        show_success(self, 'Word 编辑器', 'Word 内容已保存到本机资料库。')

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
        entry = copy.deepcopy(self._current); entry['content'] = self.word_view.toPlainText(); entry['document_html'] = self.word_view.toHtml()
        if not self._confirm_unmasked_export(self._current, 'Word', text=entry['content']):
            return
        try:
            export_word_entry(entry, path)
        except OSError as exc:
            show_warning(self, '导出 Word', str(exc)); return
        show_success(self, '导出 Word', f'已导出：\n{path}')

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
        # 全量重建搜索索引（导入/批量新增后）
        from tools.personal_knowledge import rebuild_search_index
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
            '支持的文档 (*.txt *.md *.log *.sql *.json *.xml *.yaml *.yml *.csv *.docx *.xlsx)',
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
                        if os.path.splitext(path)[1].lower() == '.xlsx':
                            entries.extend(extract_workbook_entries(path, source=os.path.basename(path)))
                        else:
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
        entry = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(entry, dict):
            return
        from tools.list_pin import is_pinned, pin_action_label
        menu = QMenu(self)
        pin_act = menu.addAction(pin_action_label(is_pinned(entry), self.language))
        pin_act.triggered.connect(lambda _=False, e=entry: self._toggle_entry_pin(e))
        if not entry.get('builtin') or entry.get('builtin_source'):
            menu.addSeparator()
            menu.addAction('编辑', self._edit_entry)
            menu.addAction('删除', self._delete_entry)
        menu.exec(self.entry_list.viewport().mapToGlobal(point))

    def _toggle_entry_pin(self, entry):
        from tools.list_pin import is_pinned, set_namespace_pinned
        if not isinstance(entry, dict) or not entry.get('id'):
            return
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

    def _persist_updated_entry(self, updated, *, reload_detail=False):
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
        # 增量更新搜索索引
        from tools.personal_knowledge import update_entry_index
        update_entry_index(updated)
        self._refresh()
        if reload_detail and self._current and self._current.get('id') == updated.get('id'):
            self._show_entry_detail(updated)

    def _edit_entry(self):
        if not self._current:
            return
        dialog = KnowledgeEditDialog(self._current, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        updated = copy.deepcopy(self._current)
        updated.update(dialog.values())
        self._persist_updated_entry(updated)

    def _workbook_entries_with_password(self, path):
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
        file_filter = 'Excel 工作簿 (*.xlsx)' if is_table else '文档 (*.txt *.md *.log *.sql *.json *.xml *.yaml *.yml *.csv *.docx)'
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        start = get_dialog_start_dir('personal_doc_update')
        path, _ = get_open_file_name(
            self, '选择更新后的文件', start, file_filter,
            language=getattr(self, 'language', 'zh'),
        )
        if not path:
            return
        remember_dialog_path('personal_doc_update', path)
        try:
            if is_table:
                candidates = self._workbook_entries_with_password(path)
                if not candidates:
                    return
                replacement = next((entry for entry in candidates if entry.get('sheet_name') == self._current.get('sheet_name')), None)
                if replacement is None and len(candidates) > 1:
                    names = [entry.get('sheet_name', '') for entry in candidates]
                    name, accepted = QInputDialog.getItem(self, '选择工作表', '用哪个工作表更新当前资料：', names, 0, False)
                    if not accepted:
                        return
                    replacement = candidates[names.index(name)]
                replacement = replacement or candidates[0]
            else:
                organized = extract_document_entries(path)
                if not organized:
                    raise ValueError('文件中没有可更新的内容')
                replacement = organized[0]
        except (OSError, ValueError, PermissionError) as exc:
            show_warning(self, '更新资料', str(exc)); return
        replacement['id'] = self._current.get('id')
        replacement['title'] = self._current.get('title', replacement.get('title'))
        replacement['base_seed_id'] = self._current.get('base_seed_id')
        replacement['builtin'] = self._current.get('builtin', False)
        replacement['builtin_source'] = self._current.get('builtin_source', False)
        if is_table:
            for field in ('source', 'created_at'):
                if field in self._current:
                    replacement[field] = self._current[field]
        self._persist_updated_entry(replacement, reload_detail=is_table)
        show_success(self, '更新资料', '当前资料已经更新并保存到本机。')

    def _delete_entry(self):
        if not self._current or self._current.get('builtin'):
            return
        restore = bool(self._current.get('builtin_source'))
        prompt = f"确定恢复“{self._current.get('title')}”的内置原版吗？" if restore else f"确定删除“{self._current.get('title')}”吗？"
        if not confirm_action(
            self, '恢复内置资料' if restore else '删除内容', prompt,
            '确认恢复' if restore else '确认删除',
        ):
            return
        key = self._current.get('base_seed_id') or self._current.get('id')
        self._custom_entries = [entry for entry in self._custom_entries if (entry.get('base_seed_id') or entry.get('id')) != key]
        self._current = None
        save_custom_entries(self._custom_entries)
        # 删除搜索索引
        from tools.personal_knowledge import remove_entry_index
        remove_entry_index(key)
        self._refresh()

    def _copy_entry(self):
        if self._current:
            if self._current.get('content_type') == 'workbook_sheet':
                self._copy_all_table()
                return
            else:
                content = self._current.get('content', '')
            QApplication.clipboard().setText(content)
            # 不改按钮文案，避免点击后出现“已复制”闪烁


class DailyReportTab(QWidget):
    reminder_due = pyqtSignal(str, str)
    reports_changed = pyqtSignal()
    _REPORT_FIELDS = REPORT_FIELDS
    _ROLE_KIND = int(Qt.ItemDataRole.UserRole) + 1

    def __init__(self, language='zh'):
        super().__init__()
        self.language = language
        self._draft_save_failed = False
        self._storage_unavailable = False
        try:
            self._reports = load_reports(strict=True)
            self._drafts = load_drafts(strict=True)
        except OSError:
            self._reports, self._drafts = {}, {}
            self._storage_unavailable = True
        self._reminder = load_reminder_settings()
        self._loading = False
        self._loaded_key = ''
        # 未点保存的编辑缓存：内存 + 磁盘草稿
        self._setup_ui()
        if self._storage_unavailable:
            self.setEnabled(False)
            self.unsaved_label.setText('日报或草稿读取失败，请检查文件后重新加载。')
        self._refresh_dates()
        self._load_date(QDate.currentDate())
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._check_reminder)
        self._timer.start(30000)
        self._draft_timer = QTimer(self)
        self._draft_timer.setSingleShot(True)
        self._draft_timer.setInterval(800)
        self._draft_timer.timeout.connect(self._persist_drafts_quiet)
        self._autosave_timer = QTimer(self)
        self._autosave_timer.timeout.connect(self._autosave_tick)
        self._autosave_timer.start(45000)
        QTimer.singleShot(1200, self._check_reminder)

    def _setup_ui(self):
        from PyQt6.QtWidgets import QTreeWidget, QTreeWidgetItem, QHeaderView
        from ui.layout_metrics import SPACING_PAGE
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(SPACING_PAGE)
        self._page_root_layout = root
        # 提醒设置迁入设置页；此处仅简短状态 + 入口
        reminder = QFrame()
        reminder.setObjectName('private-reminder-card')
        reminder_layout = QHBoxLayout(reminder)
        reminder_layout.setContentsMargins(10, 6, 10, 6)
        self.reminder_status = QLabel()
        self.reminder_status.setObjectName('small-label')
        reminder_layout.addWidget(self.reminder_status, 1)
        self.quick_jot_btn = QPushButton('随手记')
        self.quick_jot_btn.setProperty('compactAction', True)
        from ui.design_system import apply_button as _apply_btn
        _apply_btn(self.quick_jot_btn, 'primary', compact=True)
        self.quick_jot_btn.clicked.connect(self._open_quick_jot_popup)
        reminder_layout.addWidget(self.quick_jot_btn)
        self.period_summary_btn = QPushButton('生成周报 / 汇总')
        self.period_summary_btn.setProperty('compactAction', True)
        self.period_summary_btn.setToolTip('将随手记与日报按【需求名】自动归并去重，一键生成周报或月度汇总')
        _apply_btn(self.period_summary_btn, 'secondary', compact=True)
        self.period_summary_btn.clicked.connect(self._open_period_summary_dialog)
        reminder_layout.addWidget(self.period_summary_btn)
        self.reminder_settings_btn = QPushButton('提醒设置')
        self.reminder_settings_btn.setProperty('compactAction', True)
        _apply_btn(self.reminder_settings_btn, 'ghost', compact=True)
        self.reminder_settings_btn.clicked.connect(self._open_reminder_settings)
        reminder_layout.addWidget(self.reminder_settings_btn)
        # 兼容旧引用（测试/外部）
        self.reminder_enabled = QCheckBox()
        self.reminder_enabled.hide()
        self.reminder_enabled.setChecked(self._reminder['enabled'])
        self.reminder_time = QTimeEdit()
        self.reminder_time.hide()
        self.reminder_time.setDisplayFormat('HH:mm')
        self.reminder_time.setTime(QTime.fromString(self._reminder['time'], 'HH:mm'))
        self.save_reminder_btn = QPushButton()
        self.save_reminder_btn.hide()
        self.reminder_hint = self.reminder_status
        root.addWidget(reminder)
        self._refresh_reminder_status()

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setObjectName('daily-report-splitter')
        splitter.setHandleWidth(16)
        splitter.setProperty('prismGutter', True)
        splitter.setChildrenCollapsible(False)
        self.splitter = splitter
        left = QFrame()
        left.setObjectName('ops-list-card')
        left.setMinimumWidth(264)
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(12, 10, 12, 12)
        left_layout.setSpacing(8)
        head = QHBoxLayout()
        history_title = QLabel('日报历史')
        history_title.setObjectName('daily-history-title')
        head.addWidget(history_title)
        head.addStretch(1)
        self.expand_all_btn = QPushButton('全部展开')
        self.expand_all_btn.setToolTip('展开全部月份')
        self.expand_all_btn.clicked.connect(lambda: self._set_all_months_expanded(True))
        self.collapse_all_btn = QPushButton('全部折叠')
        self.collapse_all_btn.setToolTip('折叠全部月份')
        self.collapse_all_btn.clicked.connect(lambda: self._set_all_months_expanded(False))
        try:
            from ui.design_system import apply_fold_button
            apply_fold_button(self.expand_all_btn, 'expand')
            apply_fold_button(self.collapse_all_btn, 'collapse')
        except Exception:
            size_compact_button(self.expand_all_btn)
            size_compact_button(self.collapse_all_btn)
        head.addWidget(self.expand_all_btn)
        head.addWidget(self.collapse_all_btn)
        left_layout.addLayout(head)
        self.date_tree = QTreeWidget()
        self.date_tree.setObjectName('ops-command-list')
        self.date_tree.setHeaderHidden(True)
        self.date_tree.setRootIsDecorated(True)
        self.date_tree.setAnimated(True)
        self.date_tree.setIndentation(10)
        self.date_tree.setItemsExpandable(True)
        self.date_tree.setExpandsOnDoubleClick(False)
        self.date_tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.date_tree.customContextMenuRequested.connect(self._show_date_menu)
        self.date_tree.currentItemChanged.connect(self._select_history)
        self.date_tree.itemClicked.connect(self._on_date_tree_clicked)
        self.date_tree.itemExpanded.connect(self._on_month_expand_changed)
        self.date_tree.itemCollapsed.connect(self._on_month_expand_changed)
        left_layout.addWidget(self.date_tree)
        # 兼容旧测试属性名
        self.date_list = self.date_tree
        splitter.addWidget(left)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setMinimumWidth(520)
        editor = QWidget()
        form_layout = QVBoxLayout(editor)
        form_layout.setContentsMargins(12, 8, 12, 12)
        form_layout.setSpacing(6)
        date_row = QHBoxLayout()
        date_row.setSpacing(8)
        date_caption = QLabel('日报日期')
        apply_caption(date_caption)
        date_row.addWidget(date_caption)
        self.date_edit = UnifiedDateEdit(QDate.currentDate())
        self.date_edit.setObjectName('release-date')
        self.date_edit.setDisplayFormat('yyyy-MM-dd')
        size_date(self.date_edit)
        self.date_edit.dateChanged.connect(self._on_date_edit_changed)
        date_row.addWidget(self.date_edit)
        self.today_btn = QPushButton('今天')
        size_compact_button(self.today_btn)
        self.today_btn.clicked.connect(self._go_today)
        date_row.addWidget(self.today_btn)
        self.import_yesterday_btn = QPushButton('带入昨日计划')
        size_compact_button(self.import_yesterday_btn)
        self.import_yesterday_btn.setToolTip('读取昨天日报的「明日计划」，填到今天的「今日完成」作为开写底稿')
        self.import_yesterday_btn.clicked.connect(self._import_yesterday_plan)
        date_row.addWidget(self.import_yesterday_btn)
        self.copy_as_today_btn = QPushButton('复制为今日')
        size_compact_button(self.copy_as_today_btn)
        self.copy_as_today_btn.setToolTip('把当前编辑中的内容一键写成今天的日报（可再改再保存）')
        self.copy_as_today_btn.clicked.connect(self._copy_as_today)
        date_row.addWidget(self.copy_as_today_btn)
        self.insert_image_btn = QPushButton('插入图片')
        size_compact_button(self.insert_image_btn)
        self.insert_image_btn.setToolTip('插入图片到当前光标所在区块（也支持粘贴 / 拖入）。默认可缩小展示，双击查看大图，也可拖右下角或右键调大小')
        self.insert_image_btn.clicked.connect(self._insert_image_to_focus)
        date_row.addWidget(self.insert_image_btn)
        date_row.addStretch()
        self.unsaved_label = QLabel('')
        self.unsaved_label.setObjectName('field-hint')
        date_row.addWidget(self.unsaved_label)
        self.delete_btn = QPushButton('删除日报')
        self.delete_btn.setObjectName('ops-delete-custom')
        size_compact_button(self.delete_btn)
        self.delete_btn.clicked.connect(self._delete_report)
        date_row.addWidget(self.delete_btn)
        self.copy_btn = QPushButton('复制 Markdown')
        size_compact_button(self.copy_btn)
        self.copy_btn.clicked.connect(self._copy_report)
        date_row.addWidget(self.copy_btn)
        self.save_btn = QPushButton('保存日报')
        self.save_btn.setObjectName('primary-btn')
        size_compact_button(self.save_btn)
        self.save_btn.clicked.connect(self._save_report)
        date_row.addWidget(self.save_btn)
        # Keep date selection, draft helpers and save actions reachable independently.
        helpers = QHBoxLayout()
        helpers.setSpacing(8)
        for button in (self.import_yesterday_btn, self.copy_as_today_btn, self.insert_image_btn):
            date_row.removeWidget(button)
            helpers.addWidget(button)
        self.renumber_btn = QPushButton('整理序号')
        size_compact_button(self.renumber_btn)
        self.renumber_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.renumber_btn.clicked.connect(lambda: self._focused_editor().renumber_paragraphs())
        helpers.addWidget(self.renumber_btn)
        helpers.addStretch(1)
        footer = QHBoxLayout()
        footer.setSpacing(8)
        date_row.removeWidget(self.unsaved_label)
        footer.addWidget(self.unsaved_label, 1)
        for button in (self.delete_btn, self.copy_btn, self.save_btn):
            date_row.removeWidget(button)
            footer.addWidget(button)
        form_layout.addLayout(date_row)
        form_layout.addLayout(helpers)
        self.completed = self._report_editor(
            form_layout, '今日完成', '完成的需求、问题处理、沟通结果……可粘贴或拖入图片',
            height=240, preferred=280, stretch=6,
        )
        self.issues = self._report_editor(
            form_layout, '问题与风险', '阻塞、风险、需要协助的事项；没有可留空……',
            height=120, preferred=120, stretch=1,
        )
        self.tomorrow = self._report_editor(
            form_layout, '明日计划', '下一步准备完成的事项……',
            height=120, preferred=120, stretch=1,
        )
        self.notes = self._report_editor(
            form_layout, '备注', '补充信息、链接、截图……',
            height=56, preferred=72, stretch=1,
        )
        self._editors = (self.completed, self.issues, self.tomorrow, self.notes)
        self._last_focused_editor = self.completed
        for ed in self._editors:
            ed.installEventFilter(self)
            ed.textChanged.connect(self._on_editor_changed)
            ed.image_error.connect(self._on_image_error)
            ed.assets_changed.connect(self._on_editor_changed)
        scroll.setWidget(editor)
        splitter.addWidget(scroll)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        try:
            from ui.splitter_prefs import install_splitter_prefs, layout_bucket
            install_splitter_prefs(
                splitter,
                defaults=[300, 744],
                defaults_for_extent=lambda extent: [300, max(520, extent - 300)],
                page_id='daily-report',
                tab_id='history-editor-v2',
                bucket=layout_bucket('standard'),
                min_sizes=[288, 520],
                accessible_name='日报历史/编辑分隔',
            )
        except Exception:
            pass
        root.addWidget(splitter, 1)
        root.addLayout(footer)

    def apply_layout_mode(self, mode, low_height=False):
        from ui.responsive import apply_splitter_orientation, editor_min_height, page_spacing_for_mode
        if hasattr(self, '_page_root_layout') and self._page_root_layout is not None:
            self._page_root_layout.setSpacing(page_spacing_for_mode(mode, low_height))
        sp = getattr(self, 'splitter', None)
        if sp is not None:
            apply_splitter_orientation(sp, mode, min_editor=editor_min_height())
            left = sp.widget(0)
            right = sp.widget(1)
            if mode in ('compact', 'narrow'):
                if left is not None:
                    left.setMinimumWidth(0)
                    left.setMinimumHeight(120 if low_height else 160)
                if right is not None:
                    right.setMinimumWidth(0)
                    right.setMinimumHeight(180 if low_height else editor_min_height())
            else:
                if left is not None:
                    left.setMinimumWidth(264)
                    left.setMinimumHeight(0)
                if right is not None:
                    right.setMinimumWidth(520)
                    right.setMinimumHeight(0)
        completed = getattr(self, 'completed', None)
        if completed is not None and hasattr(completed, 'setMinimumHeight'):
            completed.setMinimumHeight(editor_min_height())

    def _report_editor(self, layout, title, placeholder, height=72, preferred=80, stretch=1):
        label = QLabel(title)
        label.setObjectName('section-title')
        layout.addWidget(label, 0)
        editor = DailyRichEdit()
        editor.language = getattr(self, 'language', 'zh')
        editor.setPlaceholderText(placeholder)
        editor.setMinimumHeight(height)
        editor.set_preferred_height(preferred)
        policy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        policy.setVerticalStretch(stretch)
        editor.setSizePolicy(policy)
        layout.addWidget(editor, stretch)
        return editor

    def set_language(self, language):
        self.language = language
        for editor in getattr(self, '_editors', ()):
            editor.language = language
        if hasattr(self, 'renumber_btn'):
            self.renumber_btn.setText('整理序号' if language == 'zh' else 'Renumber')

    def _date_key(self):
        return self.date_edit.date().toString('yyyy-MM-dd')

    def _sync_editors_date(self, key: str):
        for ed in getattr(self, '_editors', ()):
            ed.set_report_date(key)

    def _current_values(self):
        values = {'updated_at': datetime.datetime.now().isoformat(timespec='seconds'), 'assets': []}
        assets = []
        for field, editor in zip(self._REPORT_FIELDS, self._editors):
            plain, html_val, refs = editor.export_content()
            values[field] = plain
            values[f'{field}_html'] = html_val
            assets.extend(refs)
        # 去重保序
        seen = set()
        uniq = []
        for a in assets:
            if a not in seen:
                seen.add(a)
                uniq.append(a)
        values['assets'] = uniq
        return normalize_report(values)

    def _fields_snapshot(self, source: dict | None = None) -> dict:
        return fields_snapshot(source if isinstance(source, dict) else {})

    def _is_dirty(self, key: str, values: dict | None = None) -> bool:
        current = values if values is not None else self._current_values()
        return is_report_dirty(self._reports.get(key) or {}, current)

    def _apply_report_to_editors(self, report: dict):
        data = normalize_report(report or {})
        mapping = (
            (self.completed, 'completed'),
            (self.issues, 'issues'),
            (self.tomorrow, 'tomorrow'),
            (self.notes, 'notes'),
        )
        for editor, key in mapping:
            editor.set_plain_or_html(data.get(key, ''), data.get(f'{key}_html', ''))

    def _stash_current_editors(self):
        """切换日期前：把当前未保存编辑收进草稿缓存。"""
        if self._loading or not self._loaded_key:
            return
        values = self._current_values()
        if self._is_dirty(self._loaded_key, values):
            self._drafts[self._loaded_key] = self._fields_snapshot(values)
            self._schedule_draft_persist()
        else:
            if self._loaded_key in self._drafts:
                self._drafts.pop(self._loaded_key, None)
                self._schedule_draft_persist()

    def _schedule_draft_persist(self):
        if hasattr(self, '_draft_timer'):
            self._draft_timer.start()

    def _persist_drafts_quiet(self):
        if self._storage_unavailable:
            return False
        try:
            save_drafts(self._drafts)
        except OSError:
            self._draft_save_failed = True
            self._update_unsaved_hint()
            return False
        self._draft_save_failed = False
        self._update_unsaved_hint()
        return True

    def _autosave_tick(self):
        if self._loading or not self._loaded_key:
            return
        if self._is_dirty(self._loaded_key):
            self._drafts[self._loaded_key] = self._fields_snapshot(self._current_values())
            self._persist_drafts_quiet()
            self._update_unsaved_hint()

    def _update_unsaved_hint(self):
        if not hasattr(self, 'unsaved_label'):
            return
        key = self._loaded_key or self._date_key()
        if self._storage_unavailable:
            self.unsaved_label.setText('日报或草稿读取失败，请检查文件后重新加载。')
        elif self._draft_save_failed:
            self.unsaved_label.setText('● 草稿同步失败，请检查磁盘后重试保存')
        elif self._is_dirty(key):
            self.unsaved_label.setText('● 未保存（草稿已自动缓存）' if key in self._drafts
                                      and not is_report_dirty(self._drafts[key], self._current_values())
                                      and (not hasattr(self, '_draft_timer') or not self._draft_timer.isActive())
                                      else '● 未保存')
        else:
            self.unsaved_label.setText('')

    def _on_editor_changed(self):
        if self._loading:
            return
        self._update_unsaved_hint()
        self._schedule_draft_persist()

    def _on_image_error(self, message: str):
        show_warning(self, '插入图片', message or '插入失败')

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.FocusIn and watched in getattr(self, '_editors', ()):
            self._last_focused_editor = watched
        return super().eventFilter(watched, event)

    def _focused_editor(self) -> DailyRichEdit:
        focus = self.focusWidget()
        if isinstance(focus, DailyRichEdit):
            return focus
        return self._last_focused_editor

    def _insert_image_to_focus(self):
        editor = self._focused_editor()
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        start = get_dialog_start_dir('personal_image_insert')
        paths, _ = get_open_file_names(
            self, '选择图片', start,
            'Images (*.png *.jpg *.jpeg *.gif *.webp *.bmp);;All (*.*)',
            language=getattr(self, 'language', 'zh'),
        )
        if not paths:
            return
        remember_dialog_path('personal_image_insert', paths)
        for path in paths:
            editor.insert_image_from_path(path)

    def list_date_keys(self) -> list[str]:
        """遍历历史树中的全部日期键（测试/外部用）。"""
        keys = []
        tree = self.date_tree
        for i in range(tree.topLevelItemCount()):
            group = tree.topLevelItem(i)
            for j in range(group.childCount()):
                child = group.child(j)
                if child.data(0, self._ROLE_KIND) == 'date':
                    keys.append(str(child.data(0, Qt.ItemDataRole.UserRole) or ''))
        return [k for k in keys if k]

    def _go_today(self):
        today = QDate.currentDate()
        if self.date_edit.date() != today:
            self.date_edit.setDate(today)
        else:
            self._load_date(today)

    def _on_date_edit_changed(self, date_value):
        self._load_date(date_value)

    def _date_label(self, date_value: str) -> str:
        from tools.list_pin import decorate_title, namespace_is_pinned
        today = datetime.date.today().isoformat()
        label = date_value
        if date_value == today:
            label = f'{date_value}（今天）'
        if date_value in self._drafts and self._is_dirty(date_value, self._drafts[date_value]):
            label = f'{label} · 未保存'
        elif date_value not in self._reports:
            label = f'{label} · 未写'
        pinned = namespace_is_pinned('daily_report', date_value)
        return decorate_title(label, pinned)

    def _refresh_dates(self):
        from PyQt6.QtWidgets import QTreeWidgetItem
        from tools.list_pin import namespace_is_pinned, namespace_pinned_at
        stale = [key for key, draft in list(self._drafts.items()) if not self._is_dirty(key, draft)]
        if stale:
            for key in stale:
                self._drafts.pop(key, None)
            self._schedule_draft_persist()
        current = self._date_key() if hasattr(self, 'date_edit') else ''
        today = datetime.date.today().isoformat()
        keys = set(self._reports) | set(self._drafts)
        if current:
            keys.add(current)
        keys.add(today)
        keys = {str(k)[:10] for k in keys if str(k)[:10]}

        collapsed = set(self._reminder.get('history_collapsed_months') or [])
        current_month = today[:7]
        expand_pinned = bool(self._reminder.get('history_expand_pinned', True))

        self.date_tree.blockSignals(True)
        self.date_tree.clear()
        selected = None

        pinned_dates = [d for d in keys if namespace_is_pinned('daily_report', d)]
        plain_dates = [d for d in keys if not namespace_is_pinned('daily_report', d)]
        pinned_dates.sort(key=lambda d: (namespace_pinned_at('daily_report', d), d), reverse=True)

        if pinned_dates:
            pin_header = QTreeWidgetItem([f'置顶  ·  {len(pinned_dates)}'])
            pin_header.setData(0, Qt.ItemDataRole.UserRole, '__pinned__')
            pin_header.setData(0, self._ROLE_KIND, 'pinned')
            pin_header.setFlags(Qt.ItemFlag.ItemIsEnabled)
            font = pin_header.font(0)
            font.setBold(True)
            pin_header.setFont(0, font)
            self.date_tree.addTopLevelItem(pin_header)
            pin_header.setExpanded(expand_pinned)
            for date_value in pinned_dates:
                child = QTreeWidgetItem([self._date_label(date_value)])
                child.setData(0, Qt.ItemDataRole.UserRole, date_value)
                child.setData(0, self._ROLE_KIND, 'date')
                child.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.DontShowIndicator)
                pin_header.addChild(child)
                if date_value == current:
                    selected = child

        groups = group_dates_by_month(plain_dates)
        for mk in sorted(groups.keys(), reverse=True):
            dates = groups[mk]
            written = sum(1 for d in dates if d in self._reports)
            total_days = days_in_month(mk) or len(dates)
            header_text = f'{month_label(mk, self.language)}  ·  已写 {written}/{total_days}'
            header = QTreeWidgetItem([header_text])
            header.setData(0, Qt.ItemDataRole.UserRole, mk)
            header.setData(0, self._ROLE_KIND, 'month')
            header.setFlags(Qt.ItemFlag.ItemIsEnabled)
            font = header.font(0)
            font.setBold(True)
            header.setFont(0, font)
            self.date_tree.addTopLevelItem(header)
            # 当前月：默认展开，除非在 collapsed；其它月：仅当在 expanded_months
            expanded_months = set(self._reminder.get('history_expanded_months') or [])
            if mk == current_month:
                expanded = mk not in collapsed
            else:
                expanded = mk in expanded_months
            header.setExpanded(expanded)
            for date_value in dates:
                child = QTreeWidgetItem([self._date_label(date_value)])
                child.setData(0, Qt.ItemDataRole.UserRole, date_value)
                child.setData(0, self._ROLE_KIND, 'date')
                child.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.DontShowIndicator)
                header.addChild(child)
                if date_value == current:
                    selected = child

        if selected is not None:
            self.date_tree.setCurrentItem(selected)
        self.date_tree.blockSignals(False)

    def _on_date_tree_clicked(self, item, _column=0):
        if item is None or self._loading:
            return
        if item.data(0, self._ROLE_KIND) in ('month', 'pinned'):
            item.setExpanded(not item.isExpanded())

    def _on_month_expand_changed(self, item):
        if item is None or self._loading:
            return
        kind = item.data(0, self._ROLE_KIND)
        if kind not in ('month', 'pinned'):
            return
        key = str(item.data(0, Qt.ItemDataRole.UserRole) or '')
        if kind == 'pinned':
            self._reminder['history_expand_pinned'] = bool(item.isExpanded())
            save_reminder_settings(self._reminder)
            return
        if not key:
            return
        today_month = datetime.date.today().strftime('%Y-%m')
        collapsed = set(self._reminder.get('history_collapsed_months') or [])
        expanded_months = set(self._reminder.get('history_expanded_months') or [])
        if item.isExpanded():
            collapsed.discard(key)
            if key != today_month:
                expanded_months.add(key)
        else:
            if key == today_month:
                collapsed.add(key)
            expanded_months.discard(key)
        self._reminder['history_collapsed_months'] = sorted(collapsed)
        self._reminder['history_expanded_months'] = sorted(expanded_months)
        save_reminder_settings(self._reminder)

    def _set_all_months_expanded(self, expanded: bool):
        self.date_tree.blockSignals(True)
        collapsed = set()
        expanded_months = set()
        today_month = datetime.date.today().strftime('%Y-%m')
        for i in range(self.date_tree.topLevelItemCount()):
            item = self.date_tree.topLevelItem(i)
            kind = item.data(0, self._ROLE_KIND)
            item.setExpanded(expanded)
            if kind == 'month':
                mk = str(item.data(0, Qt.ItemDataRole.UserRole) or '')
                if not mk:
                    continue
                if expanded:
                    if mk != today_month:
                        expanded_months.add(mk)
                else:
                    if mk == today_month:
                        collapsed.add(mk)
            if kind == 'pinned':
                self._reminder['history_expand_pinned'] = expanded
        self.date_tree.blockSignals(False)
        self._reminder['history_collapsed_months'] = sorted(collapsed)
        self._reminder['history_expanded_months'] = sorted(expanded_months)
        save_reminder_settings(self._reminder)

    def _show_date_menu(self, point):
        item = self.date_tree.itemAt(point)
        if not item:
            return
        kind = item.data(0, self._ROLE_KIND)
        if kind in ('month', 'pinned'):
            menu = QMenu(self)
            menu.addAction('全部展开', lambda: self._set_all_months_expanded(True))
            menu.addAction('全部折叠', lambda: self._set_all_months_expanded(False))
            menu.exec(self.date_tree.viewport().mapToGlobal(point))
            return
        date_value = item.data(0, Qt.ItemDataRole.UserRole)
        if not date_value or kind != 'date':
            return
        from tools.list_pin import namespace_is_pinned, pin_action_label, set_namespace_pinned
        pinned = namespace_is_pinned('daily_report', date_value)
        menu = QMenu(self)
        act = menu.addAction(pin_action_label(pinned, self.language if hasattr(self, 'language') else 'zh'))
        act.triggered.connect(
            lambda _=False, d=date_value, p=pinned: (
                set_namespace_pinned('daily_report', d, not p),
                self._refresh_dates(),
            )
        )
        menu.exec(self.date_tree.viewport().mapToGlobal(point))

    def _load_date(self, date_value):
        if self._loading:
            return
        # 先暂存当前编辑中的内容
        self._stash_current_editors()
        self._loading = True
        try:
            if isinstance(date_value, QDate):
                key = date_value.toString('yyyy-MM-dd')
                if self.date_edit.date() != date_value:
                    self.date_edit.blockSignals(True)
                    self.date_edit.setDate(date_value)
                    self.date_edit.blockSignals(False)
            else:
                key = str(date_value or '').strip()
                parsed = QDate.fromString(key, 'yyyy-MM-dd')
                if parsed.isValid() and self.date_edit.date() != parsed:
                    self.date_edit.blockSignals(True)
                    self.date_edit.setDate(parsed)
                    self.date_edit.blockSignals(False)
            if not key:
                key = self._date_key()
            self._sync_editors_date(key)
            # 优先未保存草稿，再回落已保存
            report = self._drafts.get(key) or self._reports.get(key) or {}
            self._apply_report_to_editors(report)
            self._loaded_key = key
            if key in self._drafts and not self._is_dirty(key):
                self._drafts.pop(key, None)
                self._schedule_draft_persist()
            self.delete_btn.setEnabled(key in self._reports)
            self._refresh_dates()
            self._update_unsaved_hint()
        finally:
            self._loading = False

    def _select_history(self, current, _previous=None):
        if not current or self._loading:
            return
        kind = current.data(0, self._ROLE_KIND)
        if kind != 'date':
            return
        date_value = current.data(0, Qt.ItemDataRole.UserRole)
        date = QDate.fromString(str(date_value), 'yyyy-MM-dd')
        if not date.isValid():
            return
        if date != self.date_edit.date():
            self.date_edit.setDate(date)
        else:
            self._load_date(date)

    def _save_report(self):
        key = self._date_key()
        self._sync_editors_date(key)
        if self._storage_unavailable:
            return
        values = self._current_values()
        try:
            latest = load_reports(strict=True)
            if latest.get(key) != self._reports.get(key):
                raise OSError('当前日期的日报已在其他入口更新，请先核对内容再保存。')
            # Persist the same text as a recovery draft before publishing the report.
            # Even if draft cleanup fails, the old draft cannot shadow newer content.
            self._drafts[key] = self._fields_snapshot(values)
            save_drafts(self._drafts)
            latest[key] = values
            save_reports(latest)
        except OSError as exc:
            self._draft_save_failed = True
            self._update_unsaved_hint()
            show_warning(self, '日报保存失败', str(exc))
            return
        self._reports = latest
        self._drafts.pop(key, None)
        draft_cleaned = self._persist_drafts_quiet()
        self._loaded_key = key
        self._refresh_dates()
        self.delete_btn.setEnabled(True)
        self._update_unsaved_hint()
        self.reports_changed.emit()
        if draft_cleaned:
            show_success(self, '日报', '日报已保存到本机。')
        else:
            show_warning(self, '日报已保存', '正文已保存，草稿清理未完成，请检查磁盘后重试保存。')

    def _copy_report(self):
        QApplication.clipboard().setText(report_markdown(self._date_key(), self._current_values()))

    def _copy_as_today(self):
        """把当前编辑内容（含未保存）一键写成今天的日报草稿。"""
        source_key = self._loaded_key or self._date_key()
        payload = self._fields_snapshot(self._current_values())
        if not any(payload.get(k) or payload.get(f'{k}_html') for k in self._REPORT_FIELDS):
            show_warning(self, '日报', '当前内容为空，没有可复制的内容。')
            return
        today = datetime.date.today().isoformat()
        today_date = QDate.currentDate()
        if source_key == today and not self._is_dirty(today, payload):
            show_info(self, '日报', '已经是今天的日报了。')
            return
        # 暂存源日草稿后切到今天并写入
        self._stash_current_editors()
        self._drafts[today] = dict(payload)
        self._schedule_draft_persist()
        self._loading = True
        try:
            if self.date_edit.date() != today_date:
                self.date_edit.blockSignals(True)
                self.date_edit.setDate(today_date)
                self.date_edit.blockSignals(False)
            self._sync_editors_date(today)
            self._apply_report_to_editors(payload)
            self._loaded_key = today
            self.delete_btn.setEnabled(today in self._reports)
            self._refresh_dates()
            self._update_unsaved_hint()
        finally:
            self._loading = False
        show_success(
            self, '日报',
            f'已把 {source_key} 的内容复制为今日（{today}）草稿，请确认后点「保存日报」。',
        )

    def _import_yesterday_plan(self):
        """把昨天「明日计划」填进今天的「今日完成」。"""
        today = datetime.date.today()
        yesterday = (today - datetime.timedelta(days=1)).isoformat()
        today_key = today.isoformat()
        source = normalize_report(self._drafts.get(yesterday) or self._reports.get(yesterday) or {})
        plan_plain = str(source.get('tomorrow') or '').strip()
        plan_html = str(source.get('tomorrow_html') or '').strip()
        if not plan_plain and not plan_html:
            show_info(self, '带入昨日计划', f'昨天（{yesterday}）没有填写明日计划。')
            return
        today_report = normalize_report(self._drafts.get(today_key) or self._reports.get(today_key) or {})
        if self._loaded_key == today_key:
            today_report = self._current_values()
        existing = str(today_report.get('completed') or '').strip()
        if existing and existing != plan_plain:
            if not confirm_action(
                self, '带入昨日计划',
                f'今天的「今日完成」已有内容。\n\n是否用昨天（{yesterday}）的明日计划覆盖？',
                confirm_text='覆盖并填入',
                danger=True,
            ):
                return
        self._stash_current_editors()
        today_date = QDate.currentDate()
        payload = dict(today_report)
        payload['completed'] = plan_plain
        payload['completed_html'] = plan_html or ''
        self._drafts[today_key] = self._fields_snapshot(payload)
        self._schedule_draft_persist()
        self._loading = True
        try:
            if self.date_edit.date() != today_date:
                self.date_edit.blockSignals(True)
                self.date_edit.setDate(today_date)
                self.date_edit.blockSignals(False)
            self._sync_editors_date(today_key)
            self._apply_report_to_editors(payload)
            self._loaded_key = today_key
            self.delete_btn.setEnabled(today_key in self._reports)
            self._refresh_dates()
            self._update_unsaved_hint()
        finally:
            self._loading = False
        show_success(
            self, '带入昨日计划',
            f'已把昨天（{yesterday}）的明日计划填入今日完成，请改完后点「保存日报」。',
        )

    def _delete_report(self):
        key = self._date_key()
        if key not in self._reports and key not in self._drafts:
            return
        if not confirm_action(
            self, '删除日报',
            f'即将删除 {key} 的日报。\n\n将同时删除当日配图文件。\n删除后无法恢复，是否继续？',
        ):
            return
        remaining = dict(self._reports)
        remaining.pop(key, None)
        try:
            if self._storage_unavailable or load_reports(strict=True) != self._reports:
                raise OSError('日报已变化，请重新加载后再删除。')
            save_reports(remaining)
        except OSError as exc:
            show_warning(self, '日报删除失败', str(exc))
            return
        self._reports = remaining
        self._drafts.pop(key, None)
        if not self._persist_drafts_quiet():
            show_warning(self, '日报已删除', '未能删除草稿，已保留配图。')
            return
        try:
            cleanup_day_assets(key)
        except OSError:
            pass
        self._loaded_key = ''
        self._refresh_dates()
        self._load_date(self.date_edit.date())
        self.reports_changed.emit()

    def select_date(self, date_str: str):
        """定位并打开指定日期（YYYY-MM-DD）的日报。"""
        key = str(date_str or '').strip()[:10]
        parsed = QDate.fromString(key, 'yyyy-MM-dd')
        if not parsed.isValid():
            return
        self._load_date(parsed)
        tree = getattr(self, 'date_tree', None)
        if tree is None:
            return
        for i in range(tree.topLevelItemCount()):
            group = tree.topLevelItem(i)
            for j in range(group.childCount()):
                child = group.child(j)
                if (
                    child.data(0, self._ROLE_KIND) == 'date'
                    and child.data(0, Qt.ItemDataRole.UserRole) == key
                ):
                    group.setExpanded(True)
                    tree.blockSignals(True)
                    tree.setCurrentItem(child)
                    tree.blockSignals(False)
                    tree.scrollToItem(child)
                    return

    def reload_from_store(self, *, focus_date: str = '', force_reload_date: str = ''):
        """从磁盘同步最新日报与草稿（首页速记/删除后调用），安全保留其他日期未保存编辑。"""
        current_key = self._loaded_key or self._date_key()
        force_key = str(force_reload_date or '').strip()[:10]
        focus_key = str(focus_date or '').strip()[:10]

        keep_current_editor = bool(
            current_key
            and current_key != force_key
            and self._is_dirty(current_key)
        )
        current_snapshot = self._fields_snapshot(self._current_values()) if keep_current_editor else None

        try:
            reports = load_reports(strict=True)
            disk_drafts = load_drafts(strict=True)
        except OSError:
            self.unsaved_label.setText('日报或草稿读取失败，保留原内容。')
            return
        self._reports = reports
        if self._storage_unavailable:
            self._storage_unavailable = False
            self.setEnabled(True)
        if keep_current_editor and current_snapshot is not None:
            disk_drafts[current_key] = current_snapshot
        self._drafts = disk_drafts

        if focus_key:
            self.select_date(focus_key)
            return

        if current_key and not keep_current_editor:
            self._loading = True
            try:
                self._sync_editors_date(current_key)
                report = self._drafts.get(current_key) or self._reports.get(current_key) or {}
                self._apply_report_to_editors(report)
                self._loaded_key = current_key
                self.delete_btn.setEnabled(current_key in self._reports)
                self._refresh_dates()
                self._update_unsaved_hint()
            finally:
                self._loading = False
        else:
            self._refresh_dates()
            if current_key:
                self.delete_btn.setEnabled(current_key in self._reports)
            self._update_unsaved_hint()

    def _open_quick_jot_popup(self):
        parent = self.window()
        opener = getattr(parent, 'open_quick_jot', None)
        if callable(opener):
            opener()
            return
        from ui.quick_jot_popup import QuickJotPopup
        if getattr(self, '_standalone_jot', None) is None:
            self._standalone_jot = QuickJotPopup(language=self.language)
            self._standalone_jot.jot.note_saved.connect(
                lambda r: self.reload_from_store(force_reload_date=str((r or {}).get('date') or ''))
            )
        self._standalone_jot.open_focused()

    def _refresh_reminder_status(self):
        self._reminder = load_reminder_settings()
        enabled = bool(self._reminder.get('enabled'))
        time_text = self._reminder.get('time') or '17:30'
        noon_on = bool(self._reminder.get('noon_enabled'))
        noon_text = self._reminder.get('noon_time') or '12:00'
        hotkey_text = str(self._reminder.get('quick_jot_hotkey') or '').strip()
        hk_part = f' · 随手记热键 {hotkey_text}' if hotkey_text else ''
        zh = self.language == 'zh'
        if hasattr(self, 'quick_jot_btn'):
            self.quick_jot_btn.setText('随手记' if zh else 'Quick Jot')
        if hasattr(self, 'period_summary_btn'):
            self.period_summary_btn.setText('生成周报 / 汇总' if zh else 'Weekly / Monthly Summary')
        if enabled:
            slots = f'{noon_text} / {time_text}' if noon_on else f'{time_text}'
            self.reminder_status.setText(
                f'到点提醒已开启 · 每天 {slots}{hk_part}' if zh else
                f'Reminder on · daily {slots}' + (f' · Hotkey {hotkey_text}' if hotkey_text else '')
            )
        else:
            self.reminder_status.setText(
                f'到点提醒未开启（可在设置开启）{hk_part}' if zh else
                'Reminder off (enable in Settings)' + (f' · Hotkey {hotkey_text}' if hotkey_text else '')
            )
        self.reminder_enabled.blockSignals(True)
        self.reminder_enabled.setChecked(enabled)
        self.reminder_enabled.blockSignals(False)
        try:
            parsed = QTime.fromString(str(time_text), 'HH:mm')
            if parsed.isValid():
                self.reminder_time.blockSignals(True)
                self.reminder_time.setTime(parsed)
                self.reminder_time.blockSignals(False)
        except Exception:
            pass

    def reload_reminder_settings(self, _settings=None):
        """设置页保存后 / 切入日报时：从磁盘刷新状态与内存缓存。"""
        self._refresh_reminder_status()

    def _open_reminder_settings(self):
        parent = self.window()
        # 先让设置页读到最新文件，再跳转
        if hasattr(parent, 'settings_panel') and hasattr(parent.settings_panel, 'reload_reminder_from_store'):
            try:
                parent.settings_panel.reload_reminder_from_store()
            except Exception:
                pass
        if hasattr(parent, 'navigate_to'):
            parent.navigate_to(7)
            return

    def _save_reminder(self):
        """兼容隐藏控件路径：仍写入同一配置文件并刷新状态。"""
        previous_time = self._reminder.get('time')
        previous_enabled = bool(self._reminder.get('enabled'))
        selected_time = self.reminder_time.time().toString('HH:mm')
        enabled = self.reminder_enabled.isChecked()
        self._reminder.update({'enabled': enabled, 'time': selected_time})
        if selected_time != previous_time or (not previous_enabled and enabled):
            self._reminder['last_reminder_date'] = ''
        self._reminder = save_reminder_settings(self._reminder)
        self._refresh_reminder_status()
        # 通知设置页（若主窗已接线）
        parent = self.window()
        if hasattr(parent, 'settings_panel') and hasattr(parent.settings_panel, 'reload_reminder_from_store'):
            try:
                parent.settings_panel.reload_reminder_from_store()
            except Exception:
                pass
        show_success(self, '日报提醒', '提醒设置已保存。')

    def _check_reminder(self):
        self._reminder = load_reminder_settings()
        self._refresh_reminder_status()
        parent = self.window()
        if hasattr(parent, '_check_daily_reminder_tick'):
            # 主窗口常驻定时器已统一接管随手记弹窗提醒，避免双触发
            return
        if not is_reminder_due(self._reminder):
            return
        today = datetime.date.today().isoformat()
        self._reminder['last_reminder_date'] = today
        self._reminder = save_reminder_settings(self._reminder)
        self._refresh_reminder_status()
        self.reminder_due.emit('PengToolsHub · 日报提醒', '到时间啦，记得整理今天的完成事项和明日计划。')

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh_reminder_status()

    def add_requirement(self, requirement):
        self.date_edit.setDate(QDate.currentDate())
        template = daily_template(requirement)
        for editor, key in ((self.completed, 'completed'), (self.tomorrow, 'tomorrow'), (self.notes, 'notes')):
            current = editor.toPlainText().strip()
            addition = template.get(key) or ''
            if addition and addition not in current:
                editor.append(addition)
        self._save_report()

    def _open_period_summary_dialog(self):
        self._stash_current_editors()
        dlg = PeriodReportDialog(
            reports=self._reports,
            drafts=self._drafts,
            language=self.language,
            parent=self,
        )
        dlg.exec()


class _PeriodPolishWorker(QThread):
    completed = pyqtSignal(str)
    failed = pyqtSignal(str)

    def __init__(self, raw_summary: str, cfg: dict, parent=None):
        super().__init__(parent)
        self._raw_summary = str(raw_summary or '')
        self._cfg = dict(cfg or {})
        self.cancelled = False

    def run(self):
        try:
            from tools.intranet_llm import chat_completions, scrub_chat_messages
            messages = [
                {
                    'role': 'system',
                    'content': (
                        '你是企业内网研发/运维/测试团队的周报精炼助手。'
                        '请在不编造任何未提及事实、不改变业务单号/表名/需求名的前提下，'
                        '将用户给出的汇总草稿润色为条理清晰、精炼专业的工作周报，保留原有分类结构。'
                    ),
                },
                {'role': 'user', 'content': self._raw_summary},
            ]
            polished = chat_completions(scrub_chat_messages(messages), cfg=self._cfg)
            if not self.cancelled:
                self.completed.emit(str(polished or '').strip())
        except Exception as exc:
            if not self.cancelled:
                self.failed.emit(str(exc))


class PeriodReportDialog(QDialog):
    """将多日随手记与日报按【需求名】自动聚类去重，生成周报/月报并支持可选内网 AI 润色。"""

    def __init__(self, *, reports: dict, drafts: dict | None = None, language: str = 'zh', parent=None):
        super().__init__(parent)
        self.language = language
        self._reports = dict(reports or {})
        self._drafts = dict(drafts or {})
        self._last_bundle: dict = {}
        self._worker: _PeriodPolishWorker | None = None
        zh = language == 'zh'
        self.setWindowTitle('生成周报 / 阶段工作汇总' if zh else 'Weekly / Period Summary')
        clamp_dialog_geometry(self, 840, 620, min_width=760, min_height=500)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)

        # 顶部筛选与润色条件卡：两行错落排版，杜绝 6 控件挤单行导致重叠或裁切
        filter_card = QFrame()
        filter_card.setObjectName('ds-muted')
        filter_layout = QVBoxLayout(filter_card)
        filter_layout.setContentsMargins(14, 12, 14, 12)
        filter_layout.setSpacing(10)

        range_row = QHBoxLayout()
        range_row.setContentsMargins(0, 0, 0, 0)
        range_row.setSpacing(8)
        preset_lbl = QLabel('统计区间' if zh else 'Range')
        apply_caption(preset_lbl, width=64)
        range_row.addWidget(preset_lbl)

        self.preset_combo = QComboBox()
        self.preset_combo.addItem('本周（周一至周日）' if zh else 'This Week', 'this_week')
        self.preset_combo.addItem('上周（周一至周日）' if zh else 'Last Week', 'last_week')
        self.preset_combo.addItem('本月（1 日至今）' if zh else 'This Month', 'this_month')
        self.preset_combo.addItem('上月全月' if zh else 'Last Month', 'last_month')
        self.preset_combo.addItem('自定义日期' if zh else 'Custom Range', 'custom')
        size_combo(self.preset_combo, 'md')
        self.preset_combo.setFixedWidth(164)
        self.preset_combo.currentIndexChanged.connect(self._on_preset_changed)
        range_row.addWidget(self.preset_combo)

        start_d, end_d = period_date_range('this_week')
        self.start_edit = UnifiedDateEdit(QDate(start_d.year, start_d.month, start_d.day))
        self.start_edit.setDisplayFormat('yyyy-MM-dd')
        size_date(self.start_edit)
        self.start_edit.dateChanged.connect(self._on_custom_date_changed)
        range_row.addWidget(self.start_edit)

        tilde_lbl = QLabel('至' if zh else 'to')
        tilde_lbl.setObjectName('field-hint')
        tilde_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        range_row.addWidget(tilde_lbl)

        self.end_edit = UnifiedDateEdit(QDate(end_d.year, end_d.month, end_d.day))
        self.end_edit.setDisplayFormat('yyyy-MM-dd')
        size_date(self.end_edit)
        self.end_edit.dateChanged.connect(self._on_custom_date_changed)
        range_row.addWidget(self.end_edit)
        range_row.addStretch(1)
        filter_layout.addLayout(range_row)

        output_row = QHBoxLayout()
        output_row.setContentsMargins(0, 0, 0, 0)
        output_row.setSpacing(10)
        fmt_lbl = QLabel('输出排版' if zh else 'Format')
        apply_caption(fmt_lbl, width=64)
        output_row.addWidget(fmt_lbl)

        self.format_combo = QComboBox()
        self.format_combo.addItem('纯文本（OA / 企微直粘）' if zh else 'Plain Text', 'plain_text')
        self.format_combo.addItem('Markdown 格式' if zh else 'Markdown', 'markdown')
        size_combo(self.format_combo, 'md')
        self.format_combo.setFixedWidth(180)
        self.format_combo.currentIndexChanged.connect(self._render_from_bundle)
        output_row.addWidget(self.format_combo)

        output_row.addStretch(1)

        self.model_combo = QComboBox()
        size_combo(self.model_combo, 'md')
        self.model_combo.setFixedWidth(210)
        self._load_models()
        output_row.addWidget(self.model_combo)

        self.polish_btn = QPushButton('✨ AI 提炼润色' if zh else '✨ AI Polish')
        apply_button(self.polish_btn, 'secondary', compact=True)
        self.polish_btn.clicked.connect(self._run_ai_polish)
        has_model = self.model_combo.currentData() is not None
        self.polish_btn.setEnabled(has_model)
        if not has_model:
            self.polish_btn.setToolTip('在「设置 → 模型服务」启用模型后可一键润色；不配模型也可直接用纯本地归并结果')
        output_row.addWidget(self.polish_btn)

        self.reset_raw_btn = QPushButton('还原本地原稿' if zh else 'Reset')
        apply_button(self.reset_raw_btn, 'ghost', compact=True)
        self.reset_raw_btn.clicked.connect(self._render_from_bundle)
        self.reset_raw_btn.hide()
        output_row.addWidget(self.reset_raw_btn)
        filter_layout.addLayout(output_row)
        layout.addWidget(filter_card)

        stats_row = QHBoxLayout()
        stats_row.setContentsMargins(2, 0, 2, 0)
        self.stats_label = QLabel()
        self.stats_label.setObjectName('field-hint')
        stats_row.addWidget(self.stats_label, 1)
        layout.addLayout(stats_row)

        self.preview_edit = QPlainTextEdit()
        self.preview_edit.setObjectName('private-content')
        self.preview_edit.setPlaceholderText('暂无区间内的日报或随手记内容…')
        layout.addWidget(self.preview_edit, 1)

        bottom = QHBoxLayout()
        hint = QLabel('提示：平时随手记带上【需求名】芯片，此处会自动按需求归类去重，可直接编辑微调后复制。' if zh else 'Items prefixed with 【Requirement】 are grouped automatically.')
        hint.setObjectName('field-hint')
        hint.setWordWrap(True)
        bottom.addWidget(hint, 1)

        self.export_btn = QPushButton('导出文件…' if zh else 'Export…')
        apply_button(self.export_btn, 'secondary', compact=True)
        self.export_btn.clicked.connect(self._export_file)
        bottom.addWidget(self.export_btn)

        self.copy_btn = QPushButton('复制全文' if zh else 'Copy Summary')
        apply_button(self.copy_btn, 'primary', compact=True, icon='copy', icon_size=15)
        self.copy_btn.clicked.connect(self._copy_text)
        bottom.addWidget(self.copy_btn)

        close_btn = QPushButton('关闭' if zh else 'Close')
        apply_button(close_btn, 'ghost', compact=True)
        close_btn.clicked.connect(self.reject)
        bottom.addWidget(close_btn)
        layout.addLayout(bottom)

        self._rebuild_summary()

    def showEvent(self, event):
        super().showEvent(event)
        play_dialog_enter(self)

    def closeEvent(self, event):
        if self._worker is not None:
            self._worker.cancelled = True
        super().closeEvent(event)

    def _load_models(self):
        try:
            from tools.intranet_llm import list_enabled_items
            items = list_enabled_items()
        except Exception:
            items = []
        self.model_combo.clear()
        for item in items:
            self.model_combo.addItem(f"{item.get('name') or ''} ({item.get('model') or ''})", item)
        if not items:
            self.model_combo.addItem('纯本地归并（未配内网模型）', None)
            self.model_combo.setEnabled(False)

    def _on_preset_changed(self):
        preset = str(self.preset_combo.currentData() or 'this_week')
        if preset != 'custom':
            s, e = period_date_range(preset)
            self.start_edit.blockSignals(True)
            self.end_edit.blockSignals(True)
            self.start_edit.setDate(QDate(s.year, s.month, s.day))
            self.end_edit.setDate(QDate(e.year, e.month, e.day))
            self.start_edit.blockSignals(False)
            self.end_edit.blockSignals(False)
        self._rebuild_summary()

    def _on_custom_date_changed(self):
        idx = self.preset_combo.findData('custom')
        if idx >= 0 and self.preset_combo.currentIndex() != idx:
            self.preset_combo.blockSignals(True)
            self.preset_combo.setCurrentIndex(idx)
            self.preset_combo.blockSignals(False)
        self._rebuild_summary()

    def _rebuild_summary(self):
        s_str = self.start_edit.date().toString('yyyy-MM-dd')
        e_str = self.end_edit.date().toString('yyyy-MM-dd')
        preset = str(self.preset_combo.currentData() or 'this_week')
        title = '工作周报' if preset in ('this_week', 'last_week') else '阶段工作汇总'
        self._last_bundle = aggregate_period_report(
            self._reports, s_str, e_str, drafts=self._drafts, title=title,
        )
        self._render_from_bundle()

    def _render_from_bundle(self):
        fmt_key = str(self.format_combo.currentData() or 'plain_text')
        text = str(self._last_bundle.get(fmt_key) or '')
        self.preview_edit.setPlainText(text)
        self.reset_raw_btn.hide()
        days = int(self._last_bundle.get('days_count') or 0)
        total = int(self._last_bundle.get('total_completed') or 0)
        groups = len(self._last_bundle.get('requirement_groups') or [])
        issues = len(self._last_bundle.get('issues') or [])
        self.stats_label.setText(
            f'已提取 {days} 天记录 · {total} 项完成产出 · {groups} 个需求专项 · {issues} 项问题风险'
            if self.language == 'zh' else
            f'{days} day(s) · {total} item(s) · {groups} requirement group(s)'
        )

    def _run_ai_polish(self):
        cfg = self.model_combo.currentData()
        if not isinstance(cfg, dict):
            return
        raw = self.preview_edit.toPlainText().strip()
        if not raw:
            return
        if self._worker is not None and self._worker.isRunning():
            return
        self.polish_btn.setEnabled(False)
        self.polish_btn.setText('正在提炼…' if self.language == 'zh' else 'Polishing…')
        worker = _PeriodPolishWorker(raw, cfg, self)
        self._worker = worker
        worker.completed.connect(self._on_polish_ok)
        worker.failed.connect(self._on_polish_fail)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _on_polish_ok(self, polished: str):
        self._worker = None
        self.polish_btn.setEnabled(True)
        self.polish_btn.setText('✨ AI 提炼润色' if self.language == 'zh' else '✨ AI Polish')
        if polished:
            self.preview_edit.setPlainText(polished)
            self.reset_raw_btn.show()

    def _on_polish_fail(self, err: str):
        self._worker = None
        self.polish_btn.setEnabled(True)
        self.polish_btn.setText('✨ AI 提炼润色' if self.language == 'zh' else '✨ AI Polish')
        show_warning(self, 'AI 润色失败', str(err or '调用内网模型异常，已保留本地汇总原稿。'))

    def _copy_text(self):
        text = self.preview_edit.toPlainText().strip()
        if not text:
            return
        QApplication.clipboard().setText(text)
        show_success(self, '阶段汇总', '已复制汇总全文到剪贴板，可直接粘贴到周报系统或企微。')

    def _export_file(self):
        text = self.preview_edit.toPlainText()
        if not text.strip():
            return
        from tools.dialog_paths import get_dialog_save_path, remember_dialog_path
        is_md = str(self.format_combo.currentData()) == 'markdown'
        ext = '.md' if is_md else '.txt'
        default_name = f"summary_{self._last_bundle.get('start_date', 'report')}_{self._last_bundle.get('end_date', '')}{ext}"
        start = get_dialog_save_path('daily_period_summary_export', default_name)
        path, _ = get_save_file_name(
            self,
            '导出工作汇总',
            start,
            'Markdown (*.md);;Text (*.txt)' if is_md else 'Text (*.txt);;Markdown (*.md)',
            language=getattr(self, 'language', 'zh'),
        )
        if not path:
            return
        remember_dialog_path('daily_period_summary_export', path)
        try:
            with open(path, 'w', encoding='utf-8') as stream:
                stream.write(text)
            show_success(self, '阶段汇总', f'已导出：{path}')
        except OSError as exc:
            show_warning(self, '导出失败', str(exc))


class PersonalPanel(QWidget):
    reminder_due = pyqtSignal(str, str)
    reports_changed = pyqtSignal()

    def __init__(self, language='zh'):
        super().__init__()
        self.language = language
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)
        try:
            from ui.page_chrome import make_page_header
            header, self.page_title, self.page_subtitle = make_page_header(
                '自我学习',
                '本地知识条目，离线整理',
                'learning',
            )
            root.addWidget(header)
        except Exception:
            self.page_title = None
            self.page_subtitle = None
        self.stack = QStackedWidget()
        self.knowledge_tab = KnowledgeTab(language)
        self.daily_tab = DailyReportTab(language)
        self.daily_tab.reminder_due.connect(self.reminder_due.emit)
        self.daily_tab.reports_changed.connect(self.reports_changed.emit)
        self.stack.addWidget(self.knowledge_tab)
        self.stack.addWidget(self.daily_tab)
        root.addWidget(self.stack, 1)
        self.set_language(language)

    def apply_layout_mode(self, mode, low_height=False):
        from ui.responsive import set_subtitle_visible
        set_subtitle_visible(getattr(self, 'page_subtitle', None), low_height)
        if hasattr(self.knowledge_tab, 'apply_layout_mode'):
            self.knowledge_tab.apply_layout_mode(mode, low_height)
        if hasattr(self.daily_tab, 'apply_layout_mode'):
            try:
                self.daily_tab.apply_layout_mode(mode, low_height)
            except Exception:
                pass

    def refresh_theme(self):
        if hasattr(self.knowledge_tab, 'refresh_theme'):
            self.knowledge_tab.refresh_theme()

    def _sync_page_header(self):
        zh = self.language == 'zh'
        on_daily = self.stack.currentWidget() is self.daily_tab
        if getattr(self, 'page_title', None) is not None:
            if on_daily:
                self.page_title.setText('日报' if zh else 'Daily Report')
            else:
                self.page_title.setText('自我学习' if zh else 'Personal Learning')
        if getattr(self, 'page_subtitle', None) is not None:
            if on_daily:
                self.page_subtitle.setText(
                    '按日整理完成事项与明日计划' if zh else 'Log completed work and tomorrow plans'
                )
            else:
                self.page_subtitle.setText(
                    '本地知识条目，离线整理' if zh else 'Local knowledge entries, offline only'
                )

    def set_language(self, language):
        self.language = language
        self.knowledge_tab.set_language(language)
        if hasattr(self.daily_tab, 'set_language'):
            self.daily_tab.set_language(language)
        else:
            self.daily_tab.language = language
        if hasattr(self.daily_tab, 'reload_reminder_settings'):
            self.daily_tab.reload_reminder_settings()
        if hasattr(self.daily_tab, 'reminder_settings_btn'):
            self.daily_tab.reminder_settings_btn.setText(
                '提醒设置' if language == 'zh' else 'Reminder settings'
            )
        self._sync_page_header()

    def open_daily_report(self, date_str: str = ''):
        self.stack.setCurrentWidget(self.daily_tab)
        self._sync_page_header()
        # 从设置页改完提醒或首页速记后切回：主动刷新提醒与日报列表
        if hasattr(self.daily_tab, 'reload_reminder_settings'):
            self.daily_tab.reload_reminder_settings()
        if hasattr(self.daily_tab, 'reload_from_store'):
            self.daily_tab.reload_from_store(focus_date=date_str)

    def open_learning(self):
        self.stack.setCurrentWidget(self.knowledge_tab)
        self._sync_page_header()

    def reload_reminder_settings(self, settings=None):
        """主窗口：设置页保存提醒后回调。"""
        if hasattr(self.daily_tab, 'reload_reminder_settings'):
            self.daily_tab.reload_reminder_settings(settings)

    def add_requirement_to_daily(self, requirement):
        self.open_daily_report()
        self.daily_tab.add_requirement(requirement)
