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


from panels.knowledge_tab import (
    KnowledgeEditDialog,
    KnowledgeTab,
    PasteKnowledgeDialog,
    _WorkbookTable,
)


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
