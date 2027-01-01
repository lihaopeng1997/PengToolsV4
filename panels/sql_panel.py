# -*- coding: utf-8 -*-
import copy
import os
import shutil
import sys

from PyQt6.QtCore import QDate, QThread, QTimer, Qt, pyqtSignal
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDateEdit, QDialog, QFormLayout,
    QFrame, QGroupBox, QHBoxLayout, QLabel, QLineEdit,
    QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QSplitter, QTableWidget,
    QTableWidgetItem, QTabWidget, QVBoxLayout, QWidget,
)
from ui.file_dialog import get_existing_directory, get_open_file_names

from config import DELIVERY_TEMPLATE, VALIDATION_TEMPLATE, load_last_choices, load_systems, save_systems, update_last_choices
from tools.sql_tool import (
    build_sql_package, classify_sql_type, export_sql_package,
    deduplicate_sql_statements, generate_reverse_sql, get_output_path,
    read_file_auto_encoding, split_mixed_sql, validate_oracle_sql,
    validate_oracle_sql_detailed,
)
from tools.release_prep import (
    RELEASE_SVN_URL, RELEASE_WORKBOOK_NAME, branch_name_from_svn,
    publish_release_materials, rank_requirements, release_row_from_requirement,
)
from tools.requirements import (
    apply_release_system_writeback, explode_requirement_for_release,
    has_unassigned_sql_when_multi_system, load_requirements,
    merged_sql_for_system, requirement_codes_display, requirement_identity, save_requirements,
)
from ui.aurora_progress import AuroraProgress
from ui.confirm_dialog import confirm_action, offer_next_steps, show_error, show_info, show_success, show_warning
from ui.design_system import apply_button, apply_module_tabs
from ui.table_utils import autofit_columns
from ui.field_metrics import (
    apply_form, size_caption, size_combo, size_compact_button, size_date,
    size_enum_combo, size_line, size_pick_combo, size_status_pill, size_system_chip,
)
from ui.date_picker import UnifiedDateEdit


class SqlDraftWorker(QThread):
    completed = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, prompt_text, cfg, task='sql.draft', context=''):
        super().__init__()
        self.prompt_text = prompt_text
        self.cfg = cfg
        self.task = task or 'sql.draft'
        self.context = context or ''

    def run(self):
        try:
            from tools.ptools_harness import run_task
            self.completed.emit(
                run_task(
                    self.task,
                    self.prompt_text,
                    context=self.context,
                    cfg=self.cfg,
                    return_structured=True,
                )
            )
        except Exception as exc:
            self.failed.emit(str(exc))


class SqlExportWorker(QThread):
    completed = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, root, sql, system, environment, date_text, *, rollback_overrides=None):
        super().__init__()
        self.root = root
        self.sql = sql
        self.system = system
        self.environment = environment
        self.date_text = date_text
        self.rollback_overrides = rollback_overrides

    def run(self):
        try:
            self.completed.emit(export_sql_package(
                self.root, self.sql, self.system, self.environment, self.date_text,
                rollback_overrides=self.rollback_overrides,
            ))
        except Exception as exc:
            self.failed.emit(str(exc))


class SqlToolPanel(QWidget):
    task_completed = pyqtSignal()
    release_saved = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.language = 'zh'
        self._systems = load_systems()
        self._current_system_idx = 0
        self._form_labels = {}
        self._hints = {}
        self._export_worker = None
        self._has_file_input = False
        self._has_paste_input = False
        self._mixed_source_confirmed = False
        self._paste_count = 0
        self._release_requirements = []
        self._release_all_requirements = []
        self._release_date_confirmed = ''
        self._prefer_requirement_key = ''
        self._release_loaded = False
        self._draft_worker = None
        self._draft_buffer = ''
        self._draft_task = 'sql.draft'
        self._rollback_source = 'rule'  # 'rule' | 'manual' | 'ai'
        self._updating_rollback_preview = False
        self._release_reload_timer = QTimer(self)
        self._release_reload_timer.setSingleShot(True)
        self._release_reload_timer.setInterval(280)
        self._release_reload_timer.timeout.connect(self._load_release_candidates)
        self._setup_ui()
        self._load_systems()
        self._restore_last_sql_choices()
        self.set_language('zh')
        self.tabs.currentChanged.connect(self._on_sql_tab_changed)
        self._refresh_ai_draft_button()

    def _setup_ui(self):
        from ui.layout_metrics import SPACING_PAGE
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(SPACING_PAGE)
        self._page_root_layout = root

        try:
            from ui.guided_tour import make_guide_button
            from ui.page_chrome import make_page_header
            self.guide_btn = make_guide_button(self._start_guided_tour, self.language, self)
            header, self.page_title, self.page_subtitle = make_page_header(
                '发版联动',
                '整理升级 / 回滚 / 验证 SQL，按需联动发版清单',
                'release',
                trailing=self.guide_btn,
            )
            root.addWidget(header)
        except Exception:
            self.page_title = None
            self.page_subtitle = None

        # 顶栏不再放 SQL 按钮，避免切换 Sheet 时“突然冒出一排按钮”
        self.tabs = QTabWidget()
        self.tabs.setMovable(False)
        apply_module_tabs(self.tabs)
        self.tabs.addTab(self._create_processing_tab(), '')
        self.tabs.addTab(self._create_release_tab(), '')
        self.tabs.addTab(self._create_config_tab(), '')
        root.addWidget(self.tabs, 1)
        # 浮层 Loading：不进 layout，避免导出/预览时按钮与分区跳动
        self.progress = AuroraProgress(self)

    def _start_guided_tour(self):
        from ui.guided_tour import start_guided_tour
        zh = self.language == 'zh'
        if self.tabs.currentIndex() == 0:
            steps = [
                (
                    self.delivery_group,
                    '第一步：确认系统与输出目录' if zh else 'Step 1: Confirm delivery target',
                    '选择当前系统、环境（模拟/生产）、日期与输出目录，下方会实时预览目标库表头与相对目录。'
                    if zh else
                    'Pick the system, environment, date, and output folder; check the live target preview below.',
                ),
                (
                    self.input_sql,
                    '第二步：导入或粘贴升级 SQL' if zh else 'Step 2: Import or paste SQL',
                    '导入 SQL 文件或直接粘贴语句，支持检查 SQL、按规则即时生成升级/回滚/验证脚本。'
                    if zh else
                    'Import or paste SQL statements, then run validation and preview.',
                ),
                (
                    self.ai_rollback_btn,
                    '第三步：回滚 SQL 可编辑且支持 AI 增强' if zh else 'Step 3: Edit or AI-generate rollback SQL',
                    '回滚预览区可直接手工补填原值；遇到 MERGE、复杂 INSERT/UPDATE 可点「AI 生成回滚」，导出时将原样落盘。'
                    if zh else
                    'Edit rollback SQL directly or click AI Rollback for complex statements; exports keep your edits.',
                ),
            ]
        else:
            steps = [
                (
                    self.release_date,
                    '第一步：选定升级日期' if zh else 'Step 1: Choose release date',
                    '先确认本次发版日期，系统会自动推荐该日期前后需要参与升级的需求与 BUG。'
                    if zh else
                    'Pick the target release date to load candidate requirements and bugs.',
                ),
                (
                    self.tabs.tabBar(),
                    '第二步：勾选需求并核对 SQL' if zh else 'Step 2: Select items & review SQL',
                    '在「升级准备」勾选参与需求，或切回「SQL 整理」按系统核对并清洗脚本，不熟悉路径可在「系统配置」统一维护。'
                    if zh else
                    'Select requirements or switch to SQL Organize to clean scripts per system.',
                ),
                (
                    getattr(self, 'release_generate', None) or self.tabs,
                    '第三步：一键生成发版 Excel' if zh else 'Step 3: Export release workbook',
                    '确认清单无误后即可按 23 列标准模板导出生产发版 Excel，无需手工对齐表头。'
                    if zh else
                    'Export the standardized 23-column release Excel workbook in one click.',
                ),
            ]
        start_guided_tour(self, steps, module_title='发版联动' if zh else 'Release Link', language=self.language)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, 'progress'):
            self.progress.place_overlay()

    def _create_release_tab(self):
        from ui.layout_metrics import SPACING_CARD
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setSpacing(SPACING_CARD)
        layout.setContentsMargins(4, 6, 4, 4)

        # 弱步骤条：选择日期 → 勾选事项 → 生成资料
        steps = QLabel('选择日期  →  勾选事项  →  生成资料')
        steps.setObjectName('flow-steps')
        steps.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.release_steps = steps
        layout.addWidget(steps)

        # 默认摘要行：日期 / 候选数量 / 展开上下文
        summary = QFrame()
        summary.setObjectName('release-filter-zone')
        summary_layout = QHBoxLayout(summary)
        summary_layout.setContentsMargins(12, 8, 12, 8)
        summary_layout.setSpacing(10)
        date_label = QLabel('升级日期')
        date_label.setObjectName('field-caption')
        size_caption(date_label)
        summary_layout.addWidget(date_label)
        self.release_date = UnifiedDateEdit(QDate.currentDate())
        self.release_date.setObjectName('release-date')
        self.release_date.setDisplayFormat('yyyy-MM-dd')
        size_date(self.release_date)
        self.release_date.dateChanged.connect(self._release_date_changed)
        summary_layout.addWidget(self.release_date)
        self.refresh_release_btn = QPushButton('刷新候选')
        apply_button(self.refresh_release_btn, 'secondary', compact=True)
        self.refresh_release_btn.clicked.connect(self._load_release_candidates)
        summary_layout.addWidget(self.refresh_release_btn)
        select_all = QPushButton('全选')
        size_compact_button(select_all)
        select_all.clicked.connect(lambda: self._set_release_selection(True))
        summary_layout.addWidget(select_all)
        select_none = QPushButton('取消全选')
        size_compact_button(select_none)
        select_none.clicked.connect(lambda: self._set_release_selection(False))
        summary_layout.addWidget(select_none)
        self.release_count = QLabel('加载中…')
        self.release_count.setObjectName('status-pill')
        size_status_pill(self.release_count)
        self.release_count.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
        summary_layout.addWidget(self.release_count)
        summary_layout.addStretch(1)
        self.release_context_toggle = QPushButton('升级上下文 ▸')
        self.release_context_toggle.setProperty('compactAction', True)
        self.release_context_toggle.setCheckable(True)
        self.release_context_toggle.toggled.connect(self._toggle_release_context)
        summary_layout.addWidget(self.release_context_toggle)
        layout.addWidget(summary)

        # 可折叠：SVN / 发版清单目录
        self.release_context = QFrame()
        self.release_context.setObjectName('release-filter-zone')
        self.release_context.hide()
        filter_zone_layout = QVBoxLayout(self.release_context)
        filter_zone_layout.setContentsMargins(14, 10, 14, 10)
        filter_zone_layout.setSpacing(8)

        svn_row = QHBoxLayout()
        svn_label = QLabel('生产发版 SVN')
        svn_label.setObjectName('field-caption')
        size_caption(svn_label)
        svn_row.addWidget(svn_label)
        self.release_svn = QLineEdit(RELEASE_SVN_URL)
        self.release_svn.setReadOnly(True)
        self.release_svn.setObjectName('release-readonly')
        size_line(self.release_svn, 'path')
        svn_row.addWidget(self.release_svn, 1)
        copy_svn = QPushButton('复制链接')
        size_compact_button(copy_svn)
        copy_svn.clicked.connect(lambda: QApplication.clipboard().setText(RELEASE_SVN_URL))
        svn_row.addWidget(copy_svn)
        filter_zone_layout.addLayout(svn_row)

        path_row = QHBoxLayout()
        root_label = QLabel('发版清单目录')
        root_label.setObjectName('field-caption')
        size_caption(root_label)
        path_row.addWidget(root_label)
        workspace_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '02-生产环境发版任务清单'))
        default_root = workspace_root if os.path.isdir(workspace_root) and not getattr(sys, 'frozen', False) else os.path.join(os.path.expanduser('~'), 'Desktop', '02-生产环境发版任务清单')
        self.release_root = QLineEdit(default_root)
        size_line(self.release_root, 'path')
        path_row.addWidget(self.release_root, 1)
        choose_root = QPushButton('选择目录')
        size_compact_button(choose_root)
        choose_root.clicked.connect(self._choose_release_root)
        path_row.addWidget(choose_root)
        filter_zone_layout.addLayout(path_row)
        layout.addWidget(self.release_context)

        # 中区：候选表格（无重复「候选需求」标题，数量在上方 pill）
        table_zone = QFrame()
        table_zone.setObjectName('release-table-zone')
        table_zone_layout = QVBoxLayout(table_zone)
        table_zone_layout.setContentsMargins(12, 10, 12, 12)
        table_zone_layout.setSpacing(8)

        self.release_table = QTableWidget(0, 10)
        self.release_table.setObjectName('release-table')
        self.release_table.setHorizontalHeaderLabels((
            '选择', '类型', '任务编号', '标题', '上线时间', '所属系统', '开发分支 SVN',
            '前/后端', '任务内容', '升级公告',
        ))
        self.release_table.verticalHeader().setVisible(False)
        self.release_table.verticalHeader().setDefaultSectionSize(42)
        self.release_table.setAlternatingRowColors(True)
        self.release_table.setShowGrid(False)
        self.release_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.release_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.release_table.setWordWrap(False)
        self.release_table.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.release_table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.release_table.setSizePolicy(
            self.release_table.sizePolicy().horizontalPolicy(),
            self.release_table.sizePolicy().verticalPolicy(),
        )
        header = self.release_table.horizontalHeader()
        header.setObjectName('release-table-header')
        try:
            from ui.design_system import apply_list_header
            apply_list_header(header)
        except Exception:
            header.setHighlightSections(False)
            header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header.setMinimumSectionSize(52)
        widths = {0: 52, 1: 58, 2: 128, 3: 180, 4: 108, 5: 178, 6: 220, 7: 108, 8: 180, 9: 150}
        autofit_columns(self.release_table).configure(widths, minimum=True)
        table_zone_layout.addWidget(self.release_table, 1)
        layout.addWidget(table_zone, 1)

        # 底区：生成动作
        bottom_card = QFrame()
        bottom_card.setObjectName('release-generate-zone')
        bottom = QHBoxLayout(bottom_card)
        bottom.setContentsMargins(14, 12, 14, 12)
        bottom.setSpacing(10)
        gen_title = QLabel('生成升级资料')
        gen_title.setObjectName('zone-title-inline')
        bottom.addWidget(gen_title)
        self.release_no_sql = QCheckBox('本次确认无 SQL')
        bottom.addWidget(self.release_no_sql)
        extra_label = QLabel('额外 SQL 归属')
        extra_label.setObjectName('field-caption')
        extra_label.setToolTip('有 SQL 时汇总所选需求/BUG 已关联 SQL，并合并发版联动页编辑区内容。')
        bottom.addWidget(extra_label)
        self.release_extra_sql_system = QComboBox()
        self.release_extra_sql_system.setObjectName('release-extra-system')
        self.release_extra_sql_system.setToolTip('有 SQL 时汇总所选需求/BUG 已关联 SQL，并合并发版联动页编辑区内容。')
        size_combo(self.release_extra_sql_system, 'md')
        self.release_extra_sql_system.addItem('自动（单系统）', '')
        for system in self._systems:
            self.release_extra_sql_system.addItem(system['name'], system['name'])
        bottom.addWidget(self.release_extra_sql_system)
        bottom.addStretch(1)
        self.release_generate = QPushButton('生成升级材料')
        apply_button(self.release_generate, 'primary', compact=True)
        self.release_generate.clicked.connect(self._generate_release_materials)
        bottom.addWidget(self.release_generate)
        layout.addWidget(bottom_card)
        return tab

    def _toggle_release_context(self, checked):
        self.release_context.setVisible(bool(checked))
        self.release_context_toggle.setText('升级上下文 ▾' if checked else '升级上下文 ▸')

    def _choose_release_root(self):
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        start = get_dialog_start_dir('sql_release_root', self.release_root.text())
        path = get_existing_directory(
            self, '选择生产发版任务清单目录', start,
            language=getattr(self, 'language', 'zh'),
        )
        if path:
            remember_dialog_path('sql_release_root', path, is_directory=True)
            self.release_root.setText(path)

    def showEvent(self, event):
        super().showEvent(event)
        if self.tabs.currentIndex() == 1:
            self._ensure_release_candidates()
        self._refresh_ai_draft_button()

    def _on_sql_tab_changed(self, index):
        if index == 0:
            self._refresh_ai_draft_button()
        elif index == 1:
            self._ensure_release_candidates()

    def _ensure_release_candidates(self):
        if self._release_loaded:
            return
        self._load_release_candidates()

    def _release_date_changed(self):
        self._set_status_label(self.release_count, '正在加载…', '升级日期已改变，正在重新加载候选需求', max_chars=12)
        self._release_reload_timer.start()

    def _make_table_combo(self, items, current='', placeholder='请选择'):
        combo = QComboBox()
        combo.setObjectName('table-combo')
        combo.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        combo.setMinimumContentsLength(6)
        combo.setMaxVisibleItems(12)
        combo.addItem(placeholder, '')
        for value in items:
            combo.addItem(value, value)
        if current:
            index = combo.findData(current)
            combo.setCurrentIndex(index if index >= 0 else 0)
        return combo

    def _load_release_candidates(self):
        """按当前升级日期加载/刷新候选需求（替代「确认日期」）。"""
        try:
            loaded = load_requirements(strict=True)
        except OSError as exc:
            self._release_loaded = False
            show_warning(self, '升级准备', str(exc))
            return
        self._release_loaded = True
        if self._release_reload_timer.isActive():
            self._release_reload_timer.stop()
        target = self.release_date.date().toString('yyyy-MM-dd')
        self._release_date_confirmed = target
        self._release_all_requirements = loaded
        ranked = rank_requirements(self._release_all_requirements, target)
        self._release_requirements = []
        for requirement in ranked:
            for exploded in explode_requirement_for_release(requirement):
                exploded['_source_id'] = requirement.get('id')
                self._release_requirements.append(exploded)
        self.release_table.setRowCount(len(self._release_requirements))
        exact = 0
        system_names = [system['name'] for system in self._systems]
        for row, requirement in enumerate(self._release_requirements):
            date_value = str(requirement.get('actual_release_date') or requirement.get('actual_online_date') or '')[:10]
            prefer = bool(
                self._prefer_requirement_key
                and requirement_identity(requirement) == self._prefer_requirement_key
            )
            checked = date_value == target or prefer
            exact += int(checked)
            choose = QTableWidgetItem()
            choose.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
            choose.setData(Qt.ItemDataRole.UserRole, (requirement['_source_id'], requirement['_release_system']))
            choose.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
            choose.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.release_table.setItem(row, 0, choose)

            kind_item = QTableWidgetItem(str(requirement.get('record_kind', '需求') or ''))
            kind_item.setFlags(kind_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            kind_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.release_table.setItem(row, 1, kind_item)

            code_item = QTableWidgetItem(requirement_codes_display(requirement, sep=' / '))
            code_item.setFlags(code_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            code_item.setToolTip(code_item.text())
            self.release_table.setItem(row, 2, code_item)

            title = str(requirement.get('title', '') or '')
            title_item = QTableWidgetItem(title)
            title_item.setFlags(title_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            title_item.setToolTip(title)
            self.release_table.setItem(row, 3, title_item)

            date_item = QTableWidgetItem(date_value)
            date_item.setFlags(date_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            date_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.release_table.setItem(row, 4, date_item)

            current_system = self._matched_system_name(requirement.get('system', ''))
            system_combo = self._make_table_combo(system_names, current_system, '请选择系统')
            if not current_system:
                system_combo.setToolTip('请选择该需求或 BUG 实际开发的系统')
            else:
                system_combo.setToolTip(current_system)
            self.release_table.setCellWidget(row, 5, system_combo)

            editable_values = (
                requirement.get('svn_url', ''),
                requirement.get('release_scope', '后端：全部'),
                requirement.get('description') or requirement.get('title', ''),
                requirement.get('title') or requirement.get('description', ''),
            )
            for column, value in enumerate(editable_values, 6):
                item = QTableWidgetItem(str(value or ''))
                item.setToolTip(str(value or ''))
                if column == 7:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.release_table.setItem(row, column, item)
            self.release_table.setRowHeight(row, 42)
            if prefer:
                self.release_table.selectRow(row)
                self.release_table.scrollToItem(code_item)
        self._set_status_label(
            self.release_count,
            f'已载 {len(self._release_requirements)} · 勾选 {exact}',
            f'已加载 {len(self._release_requirements)} 条，自动勾选当天 {exact} 条，升级日 {target}',
            max_chars=20,
        )

    # 兼容旧测试/调用名
    def _confirm_release_date(self):
        self._load_release_candidates()

    def _set_release_selection(self, checked):
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        for row in range(self.release_table.rowCount()):
            self.release_table.item(row, 0).setCheckState(state)

    def _matched_system_name(self, value):
        wanted = str(value or '').strip()
        names = [system['name'] for system in self._systems]
        if wanted in names:
            return wanted
        return next((name for name in names if wanted and (wanted in name or name in wanted)), '')

    def _system_config(self, name):
        return next((system for system in self._systems if system.get('name') == name), None)

    def _selected_release_rows(self, latest):
        selected = []
        baseline = {item['id']: item for item in self._release_all_requirements}
        current = {item['id']: item for item in latest}
        if len(current) != len(latest) or len(baseline) != len(self._release_all_requirements):
            raise ValueError('存在重复的需求 ID，请先在需求管理中核对。')
        rows = {(item['_source_id'], item['_release_system']): item for item in self._release_requirements}
        checked_sources = set()
        for row in range(self.release_table.rowCount()):
            choice = self.release_table.item(row, 0)
            if choice.checkState() != Qt.CheckState.Checked:
                continue
            key = tuple(choice.data(Qt.ItemDataRole.UserRole) or ())
            if key not in rows:
                raise ValueError('发版候选已变化，请刷新候选。')
            requirement = rows[key]
            system_name = self.release_table.cellWidget(row, 5).currentData()
            if not system_name:
                raise ValueError(f'请为“{requirement.get("title", "") or requirement.get("code", "")}”选择所属系统')
            source_id = requirement.get('_source_id')
            source = current.get(source_id)
            if source is None or (source_id not in checked_sources and source != baseline.get(source_id)):
                raise ValueError('选中需求已发生变化或被删除，请刷新候选后重新核对 SQL 和系统。')
            checked_sources.add(source_id)
            requirement = dict(requirement)
            svn_url = self.release_table.item(row, 6).text().strip()
            requirement['svn_url'] = svn_url
            requirement['system'] = system_name
            requirement['release_scope'] = self.release_table.item(row, 7).text().strip() or '后端：全部'
            apply_release_system_writeback(
                source,
                system_name,
                svn_url=svn_url,
                release_scope=requirement['release_scope'],
            )
            if has_unassigned_sql_when_multi_system(source):
                raise ValueError(
                    f'“{requirement.get("title", "") or requirement.get("code", "")}”涉及多个系统，'
                    '请先在需求里为每条 SQL 指定归属系统。'
                )
            overrides = {
                '系统名': system_name,
                '前端：全部': requirement['release_scope'],
                '任务内容': self.release_table.item(row, 8).text().strip(),
                '升级公告': self.release_table.item(row, 9).text().strip(),
            }
            selected.append((requirement, release_row_from_requirement(requirement, self._release_date_confirmed, overrides)))
        return selected

    def _generate_release_materials(self):
        target = self.release_date.date().toString('yyyy-MM-dd')
        # 日期若已变，自动按当前日期重新加载，不打断用户再点确认
        if self._release_date_confirmed != target or not self._release_loaded:
            self._load_release_candidates()
            if not self._release_loaded:
                return
        try:
            baseline = load_requirements(strict=True)
            latest = copy.deepcopy(baseline)
            selected = self._selected_release_rows(latest)
            if not selected:
                raise ValueError('请至少勾选一个本次升级的需求或 BUG')
            root = self.release_root.text().strip()
            template = os.path.join(root, RELEASE_WORKBOOK_NAME)
            packaged_template = os.path.join(getattr(sys, '_MEIPASS', ''), 'resources', 'release_workbook_template.xlsx')
            if not os.path.isfile(template) and os.path.isfile(packaged_template):
                os.makedirs(root, exist_ok=True)
                shutil.copy2(packaged_template, template)
            if not os.path.isfile(template):
                raise ValueError(f'未找到生产发版清单模板：\n{template}')
            sql_by_system = {}
            for requirement, _row in selected:
                sql = merged_sql_for_system(requirement, requirement.get('system')).strip()
                if sql:
                    sql_by_system.setdefault(requirement['system'], []).append(sql)
            editor_sql = self.input_sql.toPlainText().strip()
            if editor_sql:
                selected_systems = {requirement['system'] for requirement, _row in selected}
                extra_system = self.release_extra_sql_system.currentData()
                if not extra_system and len(selected_systems) == 1:
                    extra_system = next(iter(selected_systems))
                if not extra_system:
                    raise ValueError('已选择多个系统，请指定“额外 SQL 归属”。')
                sql_by_system.setdefault(extra_system, []).append(editor_sql)
            if not sql_by_system and not self.release_no_sql.isChecked():
                raise ValueError('没有发现 SQL。若本次确实无 SQL，请勾选“本次确认无 SQL”后再生成。')
            date_key = target.replace('-', '')
            output_workbook = os.path.join(root, f'{os.path.splitext(RELEASE_WORKBOOK_NAME)[0]}_{date_key}.xlsx')
            workbook_source = output_workbook if os.path.isfile(output_workbook) else template
            packages = []
            for system_name, blocks in sql_by_system.items():
                system = self._system_config(system_name)
                if not system:
                    raise ValueError(f'系统“{system_name}”没有可用的 SQL 配置')
                packages.extend(build_sql_package(
                    '\n\n'.join(blocks), dict(system), system.get('prod_env_name', '生产环境'), date_key,
                ))

            def commit_ledger():
                if load_requirements(strict=True) != baseline:
                    raise ValueError('生成期间需求已更新，请刷新候选后重新生成。')
                save_requirements(latest)

            result, sql_paths = publish_release_materials(
                workbook_source, output_workbook, date_key, [row for _, row in selected], packages, commit_ledger,
            )
        except (OSError, ValueError) as exc:
            show_warning(self, '升级准备', str(exc))
            return
        # Rebuild rows and their baseline together. Never pair stale table cells with a new version.
        self._load_release_candidates()
        self.release_saved.emit()
        self.task_completed.emit()
        message = (
            f'发版清单：{result["path"]}\n'
            f'写入 Sheet：{result["sheet_name"]} 第 {result["start_row"]}-{result["end_row"]} 行\n'
            f'系统：{len(sql_by_system)} 个 · SQL 文件：{len(sql_paths)} 个'
        )
        workbook_path = result.get('path') or ''
        folder = os.path.dirname(workbook_path) if workbook_path else ''
        choice = offer_next_steps(
            self,
            '升级材料已生成',
            message,
            [
                ('open_file', '打开发版清单', bool(workbook_path and os.path.isfile(workbook_path))),
                ('open_folder', '打开目录', bool(folder and os.path.isdir(folder))),
            ],
            recommended='open_file',
        )
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices
        if choice == 'open_file' and workbook_path:
            QDesktopServices.openUrl(QUrl.fromLocalFile(workbook_path))
        elif choice == 'open_folder' and folder:
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def _create_processing_tab(self):
        from ui.layout_metrics import SPACING_CARD
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setSpacing(SPACING_CARD)
        layout.setContentsMargins(4, 6, 4, 4)

        # 三段：输入 / 预览 / 导出（去掉外层重复标题）
        # —— 输入 ——
        input_zone = QFrame()
        input_zone.setObjectName('sql-tool-zone')
        input_outer = QVBoxLayout(input_zone)
        input_outer.setContentsMargins(14, 10, 14, 10)
        input_outer.setSpacing(8)
        input_head = QHBoxLayout()
        self.input_label = QLabel('输入')
        self.input_label.setObjectName('zone-title')
        input_head.addWidget(self.input_label)
        input_head.addStretch(1)
        self.load_btn = QPushButton()
        self.load_btn.setProperty('compactAction', True)
        self.load_btn.clicked.connect(self._load_file)
        input_head.addWidget(self.load_btn)
        self.paste_btn = QPushButton()
        self.paste_btn.setProperty('compactAction', True)
        self.paste_btn.clicked.connect(self._paste_sql)
        input_head.addWidget(self.paste_btn)
        self.draft_btn = QPushButton()
        self.draft_btn.setProperty('compactAction', True)
        self.draft_btn.clicked.connect(lambda: self._run_sql_harness('sql.draft'))
        input_head.addWidget(self.draft_btn)
        self.optimize_btn = QPushButton()
        self.optimize_btn.setProperty('compactAction', True)
        self.optimize_btn.clicked.connect(lambda: self._run_sql_harness('sql.optimize'))
        input_head.addWidget(self.optimize_btn)
        self.clear_btn = QPushButton()
        self.clear_btn.setProperty('compactAction', True)
        self.clear_btn.clicked.connect(self._clear_sql)
        input_head.addWidget(self.clear_btn)
        self.status = QLabel('就绪')
        self.status.setObjectName('status-pill')
        size_status_pill(self.status)
        input_head.addWidget(self.status)
        input_outer.addLayout(input_head)

        # 左侧交付配置栏：顶标签全宽对齐 + 实时目标摘要（替代杂乱定宽横排）
        self.delivery_group = QFrame()
        self.delivery_group.setObjectName('sql-delivery-zone')
        self.delivery_group.setMinimumWidth(0)
        delivery = QVBoxLayout(self.delivery_group)
        delivery.setContentsMargins(16, 14, 16, 16)
        delivery.setSpacing(12)

        def _make_delivery_divider():
            line = QFrame()
            line.setObjectName('conn-divider')
            line.setFrameShape(QFrame.Shape.HLine)
            return line

        def _make_delivery_field(label_widget, control_widget):
            label_widget.setObjectName('conn-field-label')
            label_widget.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            label_widget.setMinimumWidth(0)
            label_widget.setMaximumWidth(16777215)
            label_widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            block = QWidget()
            block.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            box = QVBoxLayout(block)
            box.setContentsMargins(0, 0, 0, 0)
            box.setSpacing(5)
            box.addWidget(label_widget)
            box.addWidget(control_widget)
            return block

        def _style_delivery_combo(combo, min_w=0):
            combo.setFixedHeight(30)
            combo.setMinimumWidth(min_w)
            combo.setMaximumWidth(16777215)
            combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(4)
            view = combo.view()
            if view is not None:
                view.setTextElideMode(Qt.TextElideMode.ElideRight)

        # 标题行：交付配置 + 快速跳转「系统配置」
        delivery_head = QHBoxLayout()
        delivery_head.setContentsMargins(0, 0, 0, 0)
        delivery_head.setSpacing(8)
        self.delivery_title = QLabel('交付配置')
        self.delivery_title.setObjectName('zone-title')
        delivery_head.addWidget(self.delivery_title)
        delivery_head.addStretch(1)
        self.delivery_config_btn = QPushButton('系统配置')
        apply_button(self.delivery_config_btn, 'ghost', compact=True)
        self.delivery_config_btn.setFixedHeight(24)
        self.delivery_config_btn.clicked.connect(lambda: self.tabs.setCurrentIndex(2))
        delivery_head.addWidget(self.delivery_config_btn)
        delivery.addLayout(delivery_head)
        delivery.addWidget(_make_delivery_divider())

        # 1) 当前系统（全宽）
        self.work_system_label = QLabel()
        self.work_system_combo = QComboBox()
        _style_delivery_combo(self.work_system_combo, min_w=0)
        self.work_system_combo.currentIndexChanged.connect(self._on_work_system_changed)
        delivery.addWidget(_make_delivery_field(self.work_system_label, self.work_system_combo))

        self.work_system_empty = QPushButton()
        self.work_system_empty.setProperty('compactAction', True)
        self.work_system_empty.setObjectName('ghost-btn')
        self.work_system_empty.clicked.connect(lambda: self.tabs.setCurrentIndex(2))
        self.work_system_empty.hide()
        delivery.addWidget(self.work_system_empty)
        # 兼容旧 chip 引用
        self.current_system_label = QLabel()
        self.current_system_label.setObjectName('system-chip')
        self.current_system_label.hide()

        # 2) 环境 + 日期（等高两列并排，左右边缘与上下控件齐平）
        self.env_label = QLabel()
        self.env_combo = QComboBox()
        self.env_combo.addItems(['模拟环境', '生产环境'])
        _style_delivery_combo(self.env_combo, min_w=92)
        self.env_combo.currentIndexChanged.connect(self._remember_sql_choices)
        self.env_combo.currentIndexChanged.connect(self._refresh_delivery_summary)

        self.date_label = QLabel()
        self.date_edit = UnifiedDateEdit(QDate.currentDate())
        self.date_edit.setObjectName('release-date')
        self.date_edit.setDisplayFormat('yyyy-MM-dd')
        self.date_edit.setFixedHeight(30)
        self.date_edit.setMinimumWidth(116)
        self.date_edit.setMaximumWidth(16777215)
        self.date_edit.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.date_edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.date_edit.dateChanged.connect(self._refresh_delivery_summary)

        env_date_row = QHBoxLayout()
        env_date_row.setContentsMargins(0, 0, 0, 0)
        env_date_row.setSpacing(10)
        env_date_row.addWidget(_make_delivery_field(self.env_label, self.env_combo), 1)
        env_date_row.addWidget(_make_delivery_field(self.date_label, self.date_edit), 1)
        delivery.addLayout(env_date_row)

        # 3) 输出目录（输入框与「选择」按钮同行贴合）
        self.root_label = QLabel()
        self.output_root = QLineEdit(os.path.join(os.path.expanduser('~'), 'Desktop'))
        self.output_root.setFixedHeight(30)
        self.output_root.setMinimumWidth(0)
        self.output_root.setMaximumWidth(16777215)
        self.output_root.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.output_root.setToolTip(self.output_root.text())
        self.output_root.textChanged.connect(self.output_root.setToolTip)
        self.output_root.editingFinished.connect(self._remember_sql_choices)
        self.output_root.textChanged.connect(self._refresh_delivery_summary)

        self.root_btn = QPushButton()
        apply_button(self.root_btn, 'secondary', compact=True)
        self.root_btn.setFixedHeight(30)
        self.root_btn.setMinimumWidth(56)
        self.root_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.root_btn.clicked.connect(self._choose_root)

        root_input_wrap = QWidget()
        root_input_wrap.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        root_input_row = QHBoxLayout(root_input_wrap)
        root_input_row.setContentsMargins(0, 0, 0, 0)
        root_input_row.setSpacing(6)
        root_input_row.addWidget(self.output_root, 1)
        root_input_row.addWidget(self.root_btn, 0)
        delivery.addWidget(_make_delivery_field(self.root_label, root_input_wrap))

        # 路径说明紧跟在输出目录下方，仅在空/异常时显示
        self.path_note = QLabel()
        self.path_note.setObjectName('path-note')
        self.path_note.setWordWrap(True)
        self.path_note.hide()
        delivery.addWidget(self.path_note)

        # 4) 实时导出目标摘要（避免左侧大面积空白，同时直观核对目标库/文件名/目录结构）
        delivery.addWidget(_make_delivery_divider())
        summary_head = QHBoxLayout()
        summary_head.setContentsMargins(0, 0, 0, 0)
        summary_head.setSpacing(6)
        self.delivery_preview_title = QLabel('导出目标预览')
        self.delivery_preview_title.setObjectName('conn-section-title')
        summary_head.addWidget(self.delivery_preview_title)
        summary_head.addStretch(1)
        self.open_root_btn = QPushButton('打开目录')
        apply_button(self.open_root_btn, 'ghost', compact=True)
        self.open_root_btn.setFixedHeight(22)
        self.open_root_btn.clicked.connect(self._open_output_root)
        summary_head.addWidget(self.open_root_btn)
        delivery.addLayout(summary_head)

        self.delivery_summary_card = QFrame()
        self.delivery_summary_card.setObjectName('sql-delivery-summary')
        summary_body = QVBoxLayout(self.delivery_summary_card)
        summary_body.setContentsMargins(12, 10, 12, 10)
        summary_body.setSpacing(8)

        def _make_summary_item(key_attr, val_attr):
            key_lbl = QLabel()
            key_lbl.setObjectName('sql-delivery-kv-key')
            val_lbl = QLabel('—')
            val_lbl.setObjectName('sql-delivery-kv-val')
            val_lbl.setWordWrap(True)
            val_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            setattr(self, key_attr, key_lbl)
            setattr(self, val_attr, val_lbl)
            box = QVBoxLayout()
            box.setContentsMargins(0, 0, 0, 0)
            box.setSpacing(2)
            box.addWidget(key_lbl)
            box.addWidget(val_lbl)
            summary_body.addLayout(box)

        _make_summary_item('summary_db_key', 'summary_db_val')
        _make_summary_item('summary_file_key', 'summary_file_val')
        _make_summary_item('summary_dir_key', 'summary_dir_val')
        delivery.addWidget(self.delivery_summary_card)
        delivery.addStretch(1)

        self.input_sql = QPlainTextEdit()
        self.input_sql.setObjectName('sql-input-editor')
        from ui.design_system import mono_font
        self.input_sql.setFont(mono_font())
        from ui.responsive import editor_min_height as _editor_min_h
        self.input_sql.setMinimumHeight(_editor_min_h())
        self.input_sql.textChanged.connect(self._reset_sources_if_empty)
        self.input_sql.textChanged.connect(self._refresh_path_note_visibility)
        self.output_root.textChanged.connect(self._refresh_path_note_visibility)
        input_outer.addWidget(self.input_sql, 1)
        self.processing_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.processing_splitter.setHandleWidth(16)
        self.processing_splitter.setProperty('prismGutter', True)
        self.processing_splitter.addWidget(self.delivery_group)
        processing_right = QWidget()
        self.processing_right_layout = QVBoxLayout(processing_right)
        self.processing_right_layout.setContentsMargins(0, 0, 0, 0)
        self.processing_right_layout.setSpacing(16)
        self.processing_right_layout.addWidget(input_zone, 1)
        self.processing_splitter.addWidget(processing_right)
        self.processing_splitter.setStretchFactor(0, 0)
        self.processing_splitter.setStretchFactor(1, 1)
        from ui.splitter_prefs import install_splitter_prefs
        install_splitter_prefs(self.processing_splitter, defaults=[350, 794],
            defaults_for_extent=lambda extent: [350, max(420, extent - 350)],
            min_sizes=[260, 420], page_id='release-sql', tab_id='context-editor-v2',
            accessible_name='SQL交付上下文与编辑预览分隔')
        self.processing_scroll = QScrollArea()
        self.processing_scroll.setWidgetResizable(True)
        self.processing_scroll.setFrameShape(QFrame.Shape.NoFrame)
        processing_host = QWidget()
        processing_host_layout = QVBoxLayout(processing_host)
        processing_host_layout.setContentsMargins(0, 0, 0, 0)
        processing_host_layout.addWidget(self.processing_splitter)
        self.processing_scroll.setWidget(processing_host)
        layout.addWidget(self.processing_scroll, 1)

        # —— 预览 ——
        preview_zone = QFrame()
        preview_zone.setObjectName('sql-editor-zone')
        preview_outer = QVBoxLayout(preview_zone)
        preview_outer.setContentsMargins(12, 10, 12, 12)
        preview_outer.setSpacing(8)
        preview_head = QHBoxLayout()
        preview_head.setContentsMargins(0, 0, 0, 0)
        preview_head.setSpacing(8)
        self.preview_label = QLabel('预览')
        self.preview_label.setObjectName('zone-title')
        preview_head.addWidget(self.preview_label)
        self.rollback_mode_pill = QLabel('回滚：规则生成')
        self.rollback_mode_pill.setObjectName('status-pill')
        size_status_pill(self.rollback_mode_pill)
        preview_head.addWidget(self.rollback_mode_pill)
        preview_head.addStretch(1)
        self.ai_rollback_btn = QPushButton('AI 生成回滚')
        self.ai_rollback_btn.setProperty('compactAction', True)
        self.ai_rollback_btn.clicked.connect(self._generate_ai_rollback)
        preview_head.addWidget(self.ai_rollback_btn)
        self.reset_rollback_btn = QPushButton('规则重置回滚')
        self.reset_rollback_btn.setProperty('compactAction', True)
        self.reset_rollback_btn.setEnabled(False)
        self.reset_rollback_btn.clicked.connect(self._reset_rollback_to_rule)
        preview_head.addWidget(self.reset_rollback_btn)
        preview_outer.addLayout(preview_head)
        self.preview_tabs = QTabWidget()
        apply_module_tabs(self.preview_tabs)
        self.upgrade_preview = self._preview_editor()
        self.rollback_preview = self._preview_editor(read_only=False)
        self.rollback_preview.setPlaceholderText(
            '点击「生成预览」按规则生成回滚 SQL，或点击「AI 生成回滚」智能生成；此处可直接编辑，导出时会保留修改。'
        )
        self.rollback_preview.textChanged.connect(self._on_rollback_preview_edited)
        self.validation_preview = self._preview_editor()
        self.preview_tabs.addTab(self.upgrade_preview, '')
        self.preview_tabs.addTab(self.rollback_preview, '')
        self.preview_tabs.addTab(self.validation_preview, '')
        preview_outer.addWidget(self.preview_tabs, 1)
        self.processing_right_layout.addWidget(preview_zone, 1)

        # —— 导出 ——
        action_zone = QFrame()
        action_zone.setObjectName('sql-action-zone')
        actions = QHBoxLayout(action_zone)
        actions.setContentsMargins(14, 10, 14, 10)
        actions.setSpacing(8)
        self.sql_action_title = QLabel('导出')
        self.sql_action_title.setObjectName('zone-title-inline')
        actions.addWidget(self.sql_action_title)
        self.analyze_btn = QPushButton()
        self.analyze_btn.setProperty('compactAction', True)
        self.analyze_btn.clicked.connect(self._analyze)
        actions.addWidget(self.analyze_btn)
        self.preview_btn = QPushButton()
        self.preview_btn.setProperty('compactAction', True)
        self.preview_btn.clicked.connect(self._preview_package)
        actions.addWidget(self.preview_btn)
        actions.addStretch()
        self.export_btn = QPushButton()
        apply_button(self.export_btn, 'secondary', compact=True)
        self.export_btn.clicked.connect(self._export_package)
        actions.addWidget(self.export_btn)
        layout.addWidget(action_zone)

        # 兼容旧属性名（set_language / 测试）
        self.sql_tool_title = self.input_label
        self.delivery_zone_title = self.delivery_title
        self.sql_editor_title = self.preview_label
        return tab

    def _open_output_root(self):
        root = self.output_root.text().strip() if hasattr(self, 'output_root') else ''
        if not root or not os.path.isdir(root):
            show_warning(
                self,
                '打开目录' if self.language == 'zh' else 'Open folder',
                '请先选择存在的输出目录。' if self.language == 'zh' else 'Choose an existing output directory first.',
            )
            return
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl.fromLocalFile(root))

    def _refresh_delivery_summary(self, *_args):
        if not hasattr(self, 'summary_db_val'):
            return
        zh = self.language == 'zh'
        system = self._get_system()
        root = self.output_root.text().strip() if hasattr(self, 'output_root') else ''
        if hasattr(self, 'open_root_btn'):
            self.open_root_btn.setEnabled(bool(root and os.path.isdir(root)))
        if not system:
            self.summary_db_val.setText('未选择系统' if zh else 'No system selected')
            self.summary_file_val.setText('—')
            self.summary_dir_val.setText('—')
            return
        is_sim = self.env_combo.currentIndex() == 0
        addr = str(system.get('sim_addr' if is_sim else 'prod_addr') or '').strip()
        sid = str(system.get('sim_sid' if is_sim else 'prod_sid') or '').strip()
        user = str(system.get('sim_user' if is_sim else 'prod_user') or '').strip()
        db_parts = [part for part in (sid, user, addr) if part]
        self.summary_db_val.setText(' · '.join(db_parts) if db_parts else ('未配置表头信息' if zh else 'Not configured'))
        author = str(system.get('script_author') or '').strip() or '作者'
        title = str(system.get('sql_title') or system.get('name') or '').strip() or '系统'
        self.summary_file_val.setText(f'{author}-【{title}】升级SQL.sql')
        env_name = self._env_name()
        date_str = self._date_str()
        try:
            rel_path = get_output_path(system, env_name, '升级SQL', 'DML', date_str)
        except Exception:
            folder = str(system.get('system_folder') or system.get('name') or '').strip()
            rel_path = f'{date_str}/{env_name}/DML/{folder}/升级SQL'
        self.summary_dir_val.setText(rel_path)
        self.summary_dir_val.setToolTip(os.path.join(root, rel_path) if root else rel_path)

    def _refresh_path_note_visibility(self):
        root = self.output_root.text().strip() if hasattr(self, 'output_root') else ''
        if not root:
            self.path_note.setText(
                '请填写输出目录。导出时将按 日期/环境/DDL|DML/系统 组织。'
                if self.language == 'zh' else
                'Set an output directory first.'
            )
            self.path_note.show()
        elif not os.path.isdir(root):
            self.path_note.setText(
                f'目录不存在：{root}' if self.language == 'zh' else f'Missing folder: {root}'
            )
            self.path_note.show()
        else:
            self.path_note.hide()

    @staticmethod
    def _preview_editor(*, read_only=True):
        editor = QPlainTextEdit()
        editor.setReadOnly(bool(read_only))
        from ui.design_system import mono_font
        editor.setFont(mono_font())
        editor.setMinimumHeight(120)
        return editor

    def _create_config_tab(self):
        tab = QWidget()
        outer = QVBoxLayout(tab)
        outer.setContentsMargins(4, 6, 4, 4)
        outer.setSpacing(10)
        selector = QHBoxLayout()
        selector.setSpacing(8)
        self.config_system_label = QLabel()
        self.system_label = self.config_system_label
        selector.addWidget(self.config_system_label)
        self.system_combo = QComboBox()
        size_combo(self.system_combo, 'lg')
        self.system_combo.currentIndexChanged.connect(self._on_system_changed)
        selector.addWidget(self.system_combo)
        selector.addStretch()
        outer.addLayout(selector)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(2, 2, 8, 6)
        layout.setSpacing(10)

        self.identity_group = QGroupBox()
        identity_form = QFormLayout(self.identity_group)
        apply_form(identity_form)
        self.name_box = self._hinted_field(identity_form, 'name', '客户信息平台（ECIF）', '下拉框显示名称', 'Name shown in the selector')
        self.title_box = self._hinted_field(identity_form, 'title', 'ECIF', '用于文件名：【ECIF】', 'Used in filename: 【ECIF】')
        self.folder_box = self._hinted_field(identity_form, 'folder', '客户信息平台-张小龙', 'SVN 系统目录名称', 'SVN system folder name')
        self.author_box = self._hinted_field(identity_form, 'author', '李浩鹏', '用于文件名：李浩鹏-【ECIF】升级SQL.sql', 'Used as the filename prefix')
        layout.addWidget(self.identity_group)

        self.sim_group = QGroupBox()
        sim_form = QFormLayout(self.sim_group)
        apply_form(sim_form)
        self.sim_addr_box = self._hinted_field(sim_form, 'sim_addr', '192.0.2.10', '表头第一行地址', 'Header address')
        self.sim_sid_box = self._hinted_field(sim_form, 'sim_sid', 'simutfdb', '表头第二行 SID', 'Header SID')
        self.sim_user_box = self._hinted_field(sim_form, 'sim_user', 'sitecif', '表头第三行用户名', 'Header user')
        layout.addWidget(self.sim_group)

        self.prod_group = QGroupBox()
        prod_form = QFormLayout(self.prod_group)
        apply_form(prod_form)
        self.prod_addr_box = self._hinted_field(prod_form, 'prod_addr', '192.0.2.10', '表头第一行地址', 'Header address')
        self.prod_sid_box = self._hinted_field(prod_form, 'prod_sid', 'hxutf', '表头第二行 SID', 'Header SID')
        self.prod_user_box = self._hinted_field(prod_form, 'prod_user', 'ecif', '表头第三行用户名', 'Header user')
        layout.addWidget(self.prod_group)

        self.path_group = QGroupBox()
        path_form = QFormLayout(self.path_group)
        apply_form(path_form)
        self.delivery_template_box = self._hinted_field(
            path_form, 'delivery', DELIVERY_TEMPLATE,
            '示例：20260629/生产环境/DML/客户信息平台-张小龙/升级SQL',
            'Example: 20260629/生产环境/DML/客户信息平台-张小龙/升级SQL',
        )
        self.validation_template_box = self._hinted_field(
            path_form, 'validation', VALIDATION_TEMPLATE,
            '独立于 SVN 提交目录；生产执行前留存及执行后验证',
            'Outside SVN; pre-change backup and post-production verification',
        )
        layout.addWidget(self.path_group)

        buttons = QHBoxLayout()
        self.add_sys_btn = QPushButton()
        self.add_sys_btn.clicked.connect(self._add_system)
        buttons.addWidget(self.add_sys_btn)
        self.save_sys_btn = QPushButton()
        self.save_sys_btn.setObjectName('btn-secondary')
        self.save_sys_btn.clicked.connect(self._save_current)
        buttons.addWidget(self.save_sys_btn)
        self.delete_sys_btn = QPushButton()
        self.delete_sys_btn.clicked.connect(self._delete_system)
        buttons.addWidget(self.delete_sys_btn)
        for _btn in (self.add_sys_btn, self.save_sys_btn, self.delete_sys_btn):
            _btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        buttons.addStretch()
        layout.addLayout(buttons)
        layout.addStretch()
        scroll.setWidget(content)
        outer.addWidget(scroll)
        return tab

    def _hinted_field(self, form, key, example, zh_hint, en_hint):
        label = QLabel()
        self._form_labels[key] = label
        widget = QWidget()
        box = QVBoxLayout(widget)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(3)
        line_edit = QLineEdit()
        size_line(line_edit, 'std')
        line_edit.setPlaceholderText(example)
        hint = QLabel()
        hint.setObjectName('field-hint')
        hint.setProperty('zh_hint', zh_hint)
        hint.setProperty('en_hint', en_hint)
        hint.setWordWrap(True)
        self._hints[key] = hint
        box.addWidget(line_edit)
        box.addWidget(hint)
        form.addRow(label, widget)
        return line_edit

    def apply_layout_mode(self, mode, low_height=False):
        """升级准备/SQL：窄屏保留系统、环境、日期、导入/粘贴、生成主操作，并收起步条。"""
        self._layout_mode = mode
        from ui.responsive import editor_min_height, page_spacing_for_mode, set_subtitle_visible
        if hasattr(self, '_page_root_layout') and self._page_root_layout is not None:
            self._page_root_layout.setSpacing(page_spacing_for_mode(mode, low_height))
        set_subtitle_visible(getattr(self, 'page_subtitle', None), low_height or mode == 'narrow')
        if hasattr(self, 'release_steps'):
            self.release_steps.setVisible(mode not in ('narrow', 'compact'))
        if hasattr(self, 'processing_splitter'):
            from ui.splitter_prefs import install_splitter_prefs, layout_bucket
            narrow = mode in ('narrow', 'compact')
            self.processing_splitter.setOrientation(
                Qt.Orientation.Vertical if narrow else Qt.Orientation.Horizontal)
            for index in range(self.processing_splitter.count()):
                pane = self.processing_splitter.widget(index)
                pane.setMinimumWidth(0)
                pane.setMinimumHeight(0)
            install_splitter_prefs(
                self.processing_splitter,
                defaults=[280, 520] if narrow else [350, 794],
                defaults_for_extent=None if narrow else lambda extent: [350, max(420, extent - 350)],
                min_sizes=[200, 420] if narrow else [260, 420],
                page_id='release-sql', tab_id='context-editor-v2', bucket=layout_bucket(mode),
                accessible_name='SQL交付上下文与编辑预览分隔',
            )
        # The scrollable SQL workspace keeps all original actions reachable.
        for name in ('clear_btn', 'analyze_btn', 'preview_btn', 'load_btn',
                     'paste_btn', 'draft_btn', 'optimize_btn', 'ai_rollback_btn',
                     'reset_rollback_btn', 'export_btn'):
            widget = getattr(self, name, None)
            if widget is not None:
                widget.show()
        if hasattr(self, 'release_context_toggle'):
            self.release_context_toggle.setVisible(mode != 'narrow')
        min_h = editor_min_height()
        for editor_name in (
            'input_edit', 'sql_editor', 'editor', 'input_sql',
            'upgrade_preview', 'rollback_preview', 'validation_preview',
        ):
            ed = getattr(self, editor_name, None)
            if ed is not None and hasattr(ed, 'setMinimumHeight'):
                ed.setMinimumHeight(min_h if editor_name == 'input_sql' else 120)

    def set_language(self, language):
        self.language = language
        zh = language == 'zh'
        if getattr(self, 'page_title', None) is not None:
            self.page_title.setText('发版联动' if zh else 'Release Link')
        if getattr(self, 'page_subtitle', None) is not None:
            self.page_subtitle.setText(
                '整理升级 / 回滚 / 验证 SQL，按需联动发版清单'
                if zh else
                'Organize upgrade / rollback / validation SQL and release packages'
            )
        self.load_btn.setText('导入 SQL' if zh else 'Import SQL')
        self.paste_btn.setText('粘贴 SQL' if zh else 'Paste SQL')
        self.clear_btn.setText('清空' if zh else 'Clear')
        self.tabs.setTabText(0, 'SQL 整理' if zh else 'SQL Organize')
        self.tabs.setTabText(1, '升级准备' if zh else 'Release Prep')
        self.tabs.setTabText(2, '系统配置' if zh else 'Systems')
        if hasattr(self, 'release_steps'):
            self.release_steps.setText(
                '选择日期  →  勾选事项  →  生成资料'
                if zh else
                'Pick a date  →  Check items  →  Generate'
            )
        self.input_label.setText('输入' if zh else 'Input')
        self.sql_action_title.setText('导出' if zh else 'Export')
        if hasattr(self, 'delivery_title'):
            self.delivery_title.setText('交付配置' if zh else 'Delivery')
        if hasattr(self, 'delivery_config_btn'):
            self.delivery_config_btn.setText('系统配置' if zh else 'Systems')
        if hasattr(self, 'delivery_preview_title'):
            self.delivery_preview_title.setText('导出目标预览' if zh else 'Export preview')
        if hasattr(self, 'open_root_btn'):
            self.open_root_btn.setText('打开目录' if zh else 'Open')
        if hasattr(self, 'summary_db_key'):
            self.summary_db_key.setText('目标库表头（SID · 用户 · 地址）' if zh else 'Target DB header')
            self.summary_file_key.setText('导出文件名示例' if zh else 'Filename example')
            self.summary_dir_key.setText('相对输出目录' if zh else 'Output subpath')
        self.env_label.setText('环境' if zh else 'Env')
        self.env_combo.setItemText(0, '模拟环境' if zh else 'Simulation')
        self.env_combo.setItemText(1, '生产环境' if zh else 'Production')
        self.date_label.setText('日期' if zh else 'Date')
        self.root_label.setText('输出目录' if zh else 'Output')
        self.root_btn.setText('选择' if zh else 'Browse')
        self.preview_label.setText('预览' if zh else 'Preview')
        self.preview_tabs.setTabText(0, '升级 SQL' if zh else 'Upgrade SQL')
        self.preview_tabs.setTabText(1, '回滚 SQL' if zh else 'Rollback SQL')
        self.preview_tabs.setTabText(2, '验证 SQL' if zh else 'Validation SQL')
        self.analyze_btn.setText('检查 SQL' if zh else 'Check SQL')
        self.preview_btn.setText('生成预览' if zh else 'Preview')
        self.export_btn.setText('导出全部' if zh else 'Export all')
        if hasattr(self, 'draft_btn'):
            self.draft_btn.setText('编写' if zh else 'Write SQL')
            self.draft_btn.setToolTip(
                '自然语言或需求说明 → Oracle SQL 草稿，确认后才写入'
                if zh else
                'Natural language to Oracle SQL draft; apply after confirm'
            )
        if hasattr(self, 'optimize_btn'):
            self.optimize_btn.setText('优化' if zh else 'Optimize')
            self.optimize_btn.setToolTip(
                '优化当前 SQL，确认后才写入' if zh else 'Optimize current SQL; apply after confirm'
            )
        if hasattr(self, 'ai_rollback_btn'):
            self.ai_rollback_btn.setText('AI 生成回滚' if zh else 'AI Rollback')
            self.ai_rollback_btn.setToolTip(
                '使用内网 AI 分析升级 SQL（含 MERGE / 复杂 INSERT / UPDATE），生成回滚草案供复核'
                if zh else
                'Use intranet AI to generate a rollback SQL draft for review'
            )
        if hasattr(self, 'reset_rollback_btn'):
            self.reset_rollback_btn.setText('规则重置回滚' if zh else 'Reset rollback')
            self.reset_rollback_btn.setToolTip(
                '放弃手动/AI 回滚修改，重新按本地规则生成回滚 SQL'
                if zh else
                'Discard manual/AI edits and regenerate rollback SQL from rules'
            )
        self._update_rollback_mode_pill()
        self._refresh_ai_draft_button()
        self._refresh_path_note_visibility()
        self.identity_group.setTitle('系统与文件名' if zh else 'System & filename')
        self.sim_group.setTitle('模拟环境' if zh else 'Simulation')
        self.prod_group.setTitle('生产环境' if zh else 'Production')
        self.path_group.setTitle('目录模板' if zh else 'Path templates')
        names = {
            'name': ('系统名称', 'System name'), 'title': ('SQL 标题', 'SQL title'),
            'folder': ('SVN 系统目录', 'SVN system folder'), 'author': ('脚本作者', 'Script author'),
            'sim_addr': ('地址', 'Address'), 'sim_sid': ('SID', 'SID'), 'sim_user': ('用户名', 'User'),
            'prod_addr': ('地址', 'Address'), 'prod_sid': ('SID', 'SID'), 'prod_user': ('用户名', 'User'),
            'delivery': ('提交目录模板', 'Delivery template'), 'validation': ('验证目录模板', 'Validation template'),
        }
        for key, label in self._form_labels.items():
            label.setText(names[key][0 if zh else 1])
        for hint in self._hints.values():
            hint.setText(hint.property('zh_hint' if zh else 'en_hint'))
        self.add_sys_btn.setText('新增系统' if zh else 'Add system')
        self.save_sys_btn.setText('保存当前配置' if zh else 'Save current')
        self.delete_sys_btn.setText('删除系统' if zh else 'Delete system')
        ready = '就绪' if zh else 'Ready'
        if not self.status.text() or self.status.text() in ('就绪', 'Ready') or self.status.toolTip() in ('就绪', 'Ready', ''):
            self._set_status_label(self.status, ready, ready, max_chars=6)
        self.config_system_label.setText('当前配置系统' if zh else 'Configured system')
        if hasattr(self, 'work_system_label'):
            self.work_system_label.setText('当前系统' if zh else 'System')
        if hasattr(self, 'work_system_empty'):
            self.work_system_empty.setText('请先新增系统' if zh else 'Add a system first')
        self._update_current_system_label()

    def _load_systems(self):
        self.system_combo.blockSignals(True)
        self.system_combo.clear()
        self.system_combo.addItems([system['name'] for system in self._systems])
        self.system_combo.blockSignals(False)
        size_pick_combo(self.system_combo)
        if hasattr(self, 'work_system_combo'):
            self.work_system_combo.blockSignals(True)
            self.work_system_combo.clear()
            self.work_system_combo.addItems([system['name'] for system in self._systems])
            self.work_system_combo.blockSignals(False)
        if self._systems:
            self._current_system_idx = min(self._current_system_idx, len(self._systems) - 1)
            self.system_combo.setCurrentIndex(self._current_system_idx)
            if hasattr(self, 'work_system_combo'):
                self.work_system_combo.setCurrentIndex(self._current_system_idx)
            self._populate_form()
        self._update_current_system_label()
        if hasattr(self, 'release_extra_sql_system'):
            current = self.release_extra_sql_system.currentData()
            self.release_extra_sql_system.blockSignals(True)
            self.release_extra_sql_system.clear()
            self.release_extra_sql_system.addItem('自动（单系统）', '')
            for system in self._systems:
                self.release_extra_sql_system.addItem(system['name'], system['name'])
            self.release_extra_sql_system.setCurrentIndex(max(0, self.release_extra_sql_system.findData(current)))
            self.release_extra_sql_system.blockSignals(False)

    def _populate_form(self):
        system = self._get_system()
        if not system:
            return
        mapping = {
            self.name_box: 'name', self.title_box: 'sql_title', self.folder_box: 'system_folder', self.author_box: 'script_author',
            self.sim_addr_box: 'sim_addr', self.sim_sid_box: 'sim_sid', self.sim_user_box: 'sim_user',
            self.prod_addr_box: 'prod_addr', self.prod_sid_box: 'prod_sid', self.prod_user_box: 'prod_user',
            self.delivery_template_box: 'delivery_template', self.validation_template_box: 'validation_template',
        }
        for widget, key in mapping.items():
            widget.setText(system.get(key, ''))

    def _sync_form(self):
        system = self._get_system()
        if not system:
            return
        values = {
            'name': self.name_box.text().strip(), 'sql_title': self.title_box.text().strip(),
            'system_folder': self.folder_box.text().strip(), 'script_author': self.author_box.text().strip(),
            'sim_addr': self.sim_addr_box.text().strip(), 'sim_sid': self.sim_sid_box.text().strip(), 'sim_user': self.sim_user_box.text().strip(),
            'prod_addr': self.prod_addr_box.text().strip(), 'prod_sid': self.prod_sid_box.text().strip(), 'prod_user': self.prod_user_box.text().strip(),
            'delivery_template': self.delivery_template_box.text().strip() or DELIVERY_TEMPLATE,
            'validation_template': self.validation_template_box.text().strip() or VALIDATION_TEMPLATE,
            'sim_env_name': '模拟环境', 'prod_env_name': '生产环境',
        }
        system.update(values)

    def _get_system(self):
        if 0 <= self._current_system_idx < len(self._systems):
            return self._systems[self._current_system_idx]
        return None

    def _on_system_changed(self, index):
        if 0 <= index < len(self._systems):
            if index != self._current_system_idx:
                self._sync_form()
            self._current_system_idx = index
            self._populate_form()
            self._update_current_system_label()
            if hasattr(self, 'work_system_combo') and self.work_system_combo.currentIndex() != index:
                self.work_system_combo.blockSignals(True)
                self.work_system_combo.setCurrentIndex(index)
                self.work_system_combo.blockSignals(False)

    def _on_work_system_changed(self, index):
        """输入区系统下拉 → 同步配置页 system_combo。"""
        if 0 <= index < len(self._systems):
            if self.system_combo.currentIndex() != index:
                self.system_combo.setCurrentIndex(index)
            else:
                self._on_system_changed(index)
        self._remember_sql_choices()

    def _remember_sql_choices(self):
        if not hasattr(self, 'work_system_combo') or not hasattr(self, 'env_combo'):
            return
        update_last_choices(sql={
            'system': self.work_system_combo.currentText(),
            'env': self.env_combo.currentText(),
            'output_root': self.output_root.text().strip() if hasattr(self, 'output_root') else '',
        })

    def _restore_last_sql_choices(self):
        last = (load_last_choices().get('sql') or {})
        system = last.get('system')
        if system and hasattr(self, 'work_system_combo'):
            index = self.work_system_combo.findText(system)
            if index >= 0:
                self.work_system_combo.setCurrentIndex(index)
        env = last.get('env')
        if env and hasattr(self, 'env_combo'):
            index = self.env_combo.findText(env)
            if index >= 0:
                self.env_combo.blockSignals(True)
                self.env_combo.setCurrentIndex(index)
                self.env_combo.blockSignals(False)
        root = last.get('output_root')
        if root and hasattr(self, 'output_root'):
            self.output_root.setText(root)

    def _set_status_label(self, label, text, tip=None, max_chars=18):
        """状态胶囊：按内容收缩；过长省略，完整文案放 tooltip。"""
        full = str(text or '').strip()
        tip_text = (tip if tip is not None else full) or full
        label.setToolTip(tip_text)
        if len(full) > max_chars:
            label.setText(full[: max_chars - 1] + '…')
        else:
            label.setText(full)
        label.adjustSize()

    def _update_current_system_label(self):
        system = self._get_system()
        name = system.get('name', '') if system else '-'
        has_systems = bool(self._systems)
        if hasattr(self, 'work_system_combo'):
            self.work_system_combo.setVisible(has_systems)
            if hasattr(self, 'work_system_empty'):
                self.work_system_empty.setVisible(not has_systems)
            if has_systems and 0 <= self._current_system_idx < len(self._systems):
                if self.work_system_combo.currentIndex() != self._current_system_idx:
                    self.work_system_combo.blockSignals(True)
                    self.work_system_combo.setCurrentIndex(self._current_system_idx)
                    self.work_system_combo.blockSignals(False)
        if self.language == 'zh':
            short = f'系统 · {name}'
            tip = f'当前系统：{name}；如需切换，请前往“系统配置”。'
        else:
            short = f'Sys · {name}'
            tip = f'Configured system: {name}. Switch it in System Configuration.'
        self._set_status_label(self.current_system_label, short, tip, max_chars=16)
        self._refresh_delivery_summary()

    def _add_system(self):
        self._systems.append({
            'name': '新系统', 'sql_title': '新系统', 'system_folder': '新系统-提交人', 'script_author': '李浩鹏',
            'sim_addr': '', 'sim_sid': '', 'sim_user': '', 'prod_addr': '', 'prod_sid': '', 'prod_user': '',
            'sim_env_name': '模拟环境', 'prod_env_name': '生产环境',
            'delivery_template': DELIVERY_TEMPLATE, 'validation_template': VALIDATION_TEMPLATE,
        })
        self._current_system_idx = len(self._systems) - 1
        self._load_systems()

    def _save_current(self):
        self._sync_form()
        save_systems(self._systems)
        self._load_systems()
        self._set_status_label(
            self.status,
            '已保存' if self.language == 'zh' else 'Saved',
            '配置已保存' if self.language == 'zh' else 'Configuration saved',
            max_chars=8,
        )

    def _delete_system(self):
        if len(self._systems) <= 1:
            return
        name = self._systems[self._current_system_idx].get('name', '当前系统')
        if not confirm_action(
            self, '删除系统配置',
            f'即将删除系统“{name}”的 SQL 配置。\n\n已有需求数据不会被删除，但升级前必须重新选择有效系统，是否继续？',
        ):
            return
        self._systems.pop(self._current_system_idx)
        self._current_system_idx = max(0, self._current_system_idx - 1)
        save_systems(self._systems)
        self._load_systems()

    def _load_file(self):
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        start = get_dialog_start_dir('sql_import_files')
        zh = getattr(self, 'language', 'zh') == 'zh'
        paths, _ = get_open_file_names(
            self,
            '选择 SQL 文件' if zh else 'SQL',
            start,
            'SQL 文件 (*.sql *.txt);;所有文件 (*.*)' if zh else 'SQL (*.sql *.txt);;All files (*.*)',
            language=getattr(self, 'language', 'zh'),
        )
        if not paths:
            return
        remember_dialog_path('sql_import_files', paths)
        if not self._confirm_mixed_sources('file'):
            return
        try:
            parts = [(os.path.basename(path), read_file_auto_encoding(path)) for path in paths]
            self._append_sql_parts(parts, 'file')
            self._set_status_label(
                self.status,
                f'已载 {len(paths)} 个文件' if self.language == 'zh' else f'Loaded {len(paths)} file(s)',
                f'已加载 {len(paths)} 个 SQL 文件' if self.language == 'zh' else f'Loaded {len(paths)} SQL files',
                max_chars=14,
            )
            self._validate_input(show_popup=True)
        except OSError as exc:
            show_error(self, 'PengTools', str(exc))

    def _paste_sql(self):
        text = QApplication.clipboard().text()
        if not text or not self._confirm_mixed_sources('paste'):
            return
        self._paste_count += 1
        label = f'粘贴内容 {self._paste_count}' if self.language == 'zh' else f'Pasted content {self._paste_count}'
        self._append_sql_parts([(label, text)], 'paste')
        self._validate_input(show_popup=True)

    def _confirm_mixed_sources(self, incoming):
        opposite_exists = self._has_paste_input if incoming == 'file' else self._has_file_input
        if not opposite_exists or self._mixed_source_confirmed:
            return True
        zh = self.language == 'zh'
        accepted = confirm_action(
            self, 'PengTools · SQL',
            ('检测到上传文件和粘贴 SQL 将同时参与整理。继续后会合并全部语句、自动去重，再分别生成一个 DDL 和一个 DML 升级文件，是否继续？'
             if zh else
             'Uploaded files and pasted SQL will be processed together. All statements will be merged, deduplicated, then written to one DDL and one DML upgrade file. Continue?'),
            confirm_text='继续合并' if zh else 'Continue',
            danger=False,
        )
        self._mixed_source_confirmed = accepted
        return self._mixed_source_confirmed

    def _select_work_system(self, system_name: str) -> bool:
        matched = self._matched_system_name(system_name)
        if not matched or not hasattr(self, 'work_system_combo'):
            return False
        index = self.work_system_combo.findText(matched)
        if index < 0:
            return False
        self.work_system_combo.setCurrentIndex(index)
        extra = getattr(self, 'release_extra_sql_system', None)
        if extra is not None:
            extra_index = extra.findData(matched)
            if extra_index < 0:
                extra_index = extra.findText(matched)
            if extra_index >= 0:
                extra.setCurrentIndex(extra_index)
        return True

    def receive_from_requirement(self, title, sql, requirement=None):
        """需求台账送过来：有 SQL 进 SQL 整理页，没有则落到升级准备并勾上该条。"""
        requirement = requirement if isinstance(requirement, dict) else {}
        system_name = str(requirement.get('system') or '').strip()
        if system_name:
            self._select_work_system(system_name)
        text = str(sql or '').strip()
        if text:
            self._append_sql_parts([(title, text)], 'paste')
            self.tabs.setCurrentIndex(0)
            return 'sql'
        self.focus_release_requirement(requirement)
        return 'release'

    def focus_release_requirement(self, requirement=None):
        """按需求的上线日刷新候选，并保证来源条目被勾选、滚到可见。"""
        requirement = requirement if isinstance(requirement, dict) else {}
        self._prefer_requirement_key = requirement_identity(requirement)
        date_text = str(
            requirement.get('actual_release_date')
            or requirement.get('actual_online_date')
            or ''
        )[:10]
        if not date_text and requirement.get('online_month'):
            month = str(requirement.get('online_month'))
            if len(month) >= 7:
                date_text = f'{month[:7]}-01'
        if date_text:
            parsed = QDate.fromString(date_text, 'yyyy-MM-dd')
            if parsed.isValid():
                self.release_date.blockSignals(True)
                self.release_date.setDate(parsed)
                self.release_date.blockSignals(False)
        self.tabs.setCurrentIndex(1)
        self._load_release_candidates()

    def _append_sql_parts(self, parts, source_kind):
        blocks = []
        for label, content in parts:
            content = content.strip()
            if content:
                blocks.append(f'-- 来源：{label}\n{content}')
        if not blocks:
            return
        current = self.input_sql.toPlainText().strip()
        combined = '\n\n'.join(([current] if current else []) + blocks)
        self.input_sql.setPlainText(combined)
        self._has_file_input = self._has_file_input or source_kind == 'file'
        self._has_paste_input = self._has_paste_input or source_kind == 'paste'

    def _reset_sources_if_empty(self):
        if self.input_sql.toPlainText().strip():
            return
        self._has_file_input = False
        self._has_paste_input = False
        self._mixed_source_confirmed = False
        self._paste_count = 0

    def _clear_sql(self):
        self.input_sql.clear()
        self._updating_rollback_preview = True
        try:
            for editor in (self.upgrade_preview, self.rollback_preview, self.validation_preview):
                editor.clear()
        finally:
            self._updating_rollback_preview = False
        self._set_rollback_source('rule')

    def _set_rollback_source(self, source: str):
        self._rollback_source = source if source in ('rule', 'manual', 'ai') else 'rule'
        self._update_rollback_mode_pill()

    def _update_rollback_mode_pill(self):
        if not hasattr(self, 'rollback_mode_pill'):
            return
        zh = self.language == 'zh'
        mapping = {
            'rule': (
                '回滚：规则生成' if zh else 'Rollback: Rules',
                '当前回滚 SQL 由本地规则生成；可直接在「回滚 SQL」页签手工编辑或点击「AI 生成回滚」。'
                if zh else
                'Generated by deterministic rules. Edit directly or click AI Rollback.',
            ),
            'manual': (
                '回滚：已手工编辑' if zh else 'Rollback: Edited',
                '当前回滚 SQL 已手工修改，导出全部时将直接写出你编辑的内容。'
                if zh else
                'Rollback SQL has manual edits that will be exported as-is.',
            ),
            'ai': (
                '回滚：AI 已生成' if zh else 'Rollback: AI draft',
                '当前回滚 SQL 由内网 AI 生成，可继续编辑微调，导出全部时将直接写出。'
                if zh else
                'Generated by intranet AI; review/edit before exporting.',
            ),
        }
        text, tip = mapping.get(self._rollback_source, mapping['rule'])
        self._set_status_label(self.rollback_mode_pill, text, tip, max_chars=16)
        if hasattr(self, 'reset_rollback_btn'):
            self.reset_rollback_btn.setEnabled(self._rollback_source != 'rule')

    def _on_rollback_preview_edited(self):
        if self._updating_rollback_preview:
            return
        if self.rollback_preview.toPlainText().strip():
            if self._rollback_source == 'rule':
                self._set_rollback_source('manual')
        else:
            self._set_rollback_source('rule')

    def _reset_rollback_to_rule(self):
        self._set_rollback_source('rule')
        self._preview_package(force_rule_rollback=True)
        self.preview_tabs.setCurrentIndex(1)

    def _collect_rollback_overrides(self, sql: str) -> dict | None:
        """提取预览区中用户手工编辑或 AI 生成的回滚 SQL，供导出与预览复用。"""
        if self._rollback_source == 'rule':
            return None
        raw = self.rollback_preview.toPlainText().strip()
        if not raw:
            return None
        import re
        # 1) 识别 ===== <relative_path> ===== 或 -- ===== DDL ===== 段落标记
        marker_re = re.compile(r'^(?:--\s*)?={3,}\s*(.+?)\s*={3,}\s*$', re.MULTILINE)
        matches = list(marker_re.finditer(raw))
        if matches:
            overrides = {}
            for idx, match in enumerate(matches):
                key = match.group(1).strip()
                start = match.end()
                end = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw)
                body = raw[start:end].strip()
                if not body:
                    continue
                overrides[key] = body
                upper_key = key.upper()
                if upper_key in ('DDL', 'DML'):
                    overrides[upper_key] = body
                elif f'{os.sep}DDL{os.sep}' in upper_key or '/DDL/' in upper_key or '\\DDL\\' in upper_key:
                    overrides['DDL'] = body
                elif f'{os.sep}DML{os.sep}' in upper_key or '/DML/' in upper_key or '\\DML\\' in upper_key:
                    overrides['DML'] = body
            if overrides:
                return overrides
        # 2) 单段回滚：如果升级 SQL 同时包含 DDL 和 DML，则智能按 DDL/DML 拆成两份回滚
        split = split_mixed_sql(sql)
        if split['ddl'].strip() and split['dml'].strip():
            rb_split = split_mixed_sql(raw)
            overrides = {}
            if rb_split['ddl'].strip():
                overrides['DDL'] = rb_split['ddl'].strip()
            if rb_split['dml'].strip():
                overrides['DML'] = rb_split['dml'].strip()
            if overrides:
                return overrides
        return {'ALL': raw}

    def _prepared_sql(self):
        return deduplicate_sql_statements(self.input_sql.toPlainText())

    def _choose_root(self):
        from tools.dialog_paths import get_dialog_start_dir, remember_dialog_path
        start = get_dialog_start_dir('sql_output_root', self.output_root.text())
        zh = getattr(self, 'language', 'zh') == 'zh'
        path = get_existing_directory(
            self,
            '选择输出目录' if zh else 'Output',
            start,
            language=getattr(self, 'language', 'zh'),
        )
        if path:
            remember_dialog_path('sql_output_root', path, is_directory=True)
            self.output_root.setText(path)

    def _env_name(self):
        system = self._get_system()
        return system.get('sim_env_name', '模拟环境') if self.env_combo.currentIndex() == 0 else system.get('prod_env_name', '生产环境')

    def _date_str(self):
        return self.date_edit.date().toString('yyyyMMdd')

    def _refresh_ai_draft_button(self):
        try:
            from tools.intranet_llm import is_enabled
            ready = is_enabled()
        except Exception:
            ready = False
        tip = '请先在设置中启用内网模型并探测成功' if self.language == 'zh' else 'Enable the intranet model in Settings first'
        for name in ('draft_btn', 'optimize_btn', 'ai_rollback_btn'):
            btn = getattr(self, name, None)
            if btn is None:
                continue
            btn.setEnabled(ready)
            if not ready:
                btn.setToolTip(tip)

    def _generate_ai_rollback(self):
        self._run_sql_harness('sql.rollback')

    def _run_sql_harness(self, task: str):
        from tools.intranet_llm import is_enabled, load_ai_local
        zh = self.language == 'zh'
        if not is_enabled():
            show_warning(
                self, 'PengTools · SQL',
                '未启用内网模型。请到设置填写 Base URL 并探测。' if zh else 'Intranet model is not enabled.',
            )
            return
        prompt = self.input_sql.toPlainText().strip()
        if not prompt:
            show_warning(
                self, 'PengTools · SQL',
                '请先在输入框填写需要整理的 SQL。' if zh else 'Enter SQL in the input box first.',
            )
            return
        label_map = {
            'sql.optimize': ('优化', 'Optimize'),
            'sql.rollback': ('生成回滚 SQL', 'Generate rollback SQL'),
            'sql.draft': ('编写', 'Draft'),
        }
        label = label_map.get(task, ('编写', 'Draft'))[0 if zh else 1]
        if not confirm_action(
            self, 'PengTools · SQL',
            (f'将把当前输入发给内网模型做「{label}」，不会自动导出或写入 SVN。是否继续？'
             if zh else
             f'Send the current text to the intranet model ({label}). It will not export or write SVN. Continue?'),
            confirm_text=label if zh else 'Generate',
            danger=False,
        ):
            return
        context = ''
        if task == 'sql.rollback':
            cleaned_sql, _ = self._prepared_sql()
            prompt = cleaned_sql or prompt
            split = split_mixed_sql(prompt)
            ctx_parts = []
            system = self._get_system()
            if system:
                ctx_parts.append(f"目标系统：{system.get('name', '')} · 环境：{self._env_name()}")
            if split['ddl'].strip() and split['dml'].strip():
                ctx_parts.append(
                    '当前升级 SQL 同时包含 DDL 和 DML，请分别用以下段落标题分组输出回滚语句：\n'
                    '-- ===== DDL =====\n<DDL 回滚语句>\n\n-- ===== DML =====\n<DML 回滚语句>'
                )
            rule_ref = generate_reverse_sql(prompt).strip()
            if rule_ref:
                blocks = [b.strip() for b in rule_ref.split('\n\n') if b.strip()]
                clipped_blocks: list[str] = []
                total_len = 0
                for blk in blocks:
                    add_len = len(blk) + (2 if clipped_blocks else 0)
                    if clipped_blocks and total_len + add_len > 3000:
                        break
                    clipped_blocks.append(blk)
                    total_len += add_len
                clipped_ref = '\n\n'.join(clipped_blocks)
                if len(clipped_blocks) < len(blocks):
                    clipped_ref += (
                        f'\n\n-- （以上仅展示前 {len(clipped_blocks)}/{len(blocks)} 段本地规则初稿作为格式参考，'
                        '请针对上方全部升级 SQL 输出完整回滚语句，不要省略）'
                    )
                ctx_parts.append(f'本地规则初稿（仅供参考，请修正和优化）：\n{clipped_ref}')
            context = '\n\n'.join(ctx_parts)
        for name in ('draft_btn', 'optimize_btn', 'ai_rollback_btn'):
            btn = getattr(self, name, None)
            if btn is not None:
                btn.setEnabled(False)
        busy_text = {
            'sql.optimize': '正在优化 SQL…' if zh else 'Optimizing SQL…',
            'sql.rollback': '正在用 AI 生成回滚 SQL…' if zh else 'Generating rollback SQL with AI…',
        }.get(task, '正在编写 SQL…' if zh else 'Working…')
        token = self.progress.start_busy(busy_text)
        self._draft_token = token
        self._draft_task = task
        self._draft_worker = SqlDraftWorker(prompt, load_ai_local(), task=task, context=context)
        self._draft_worker.token = token
        self._draft_worker.completed.connect(lambda text, t=token, tk=task: self._on_draft_completed(text, token=t, task=tk))
        self._draft_worker.failed.connect(lambda msg, t=token: self._on_draft_failed(msg, token=t))
        self._draft_worker.finished.connect(self._on_draft_finished)
        self._draft_worker.start()

    def on_panel_deactivated(self):
        """离开 SQL 面板时清理进度浮层。"""
        if hasattr(self, 'progress') and self.progress is not None:
            self.progress.hide_now()

    def _draft_sql_with_intranet(self):
        self._run_sql_harness('sql.draft')

    def _on_draft_completed(self, payload, *, token: int | None = None, task: str | None = None):
        if token is not None and token != getattr(self, '_draft_token', None):
            return
        active_task = task or getattr(self, '_draft_task', 'sql.draft')
        warnings: list[str] = []
        risk_level = ''
        summary = ''
        if isinstance(payload, dict):
            self._draft_buffer = str(payload.get('sql') or '').strip()
            warnings = [str(w).strip() for w in (payload.get('warnings') or ()) if str(w or '').strip()]
            risk_level = str(payload.get('risk_level') or '').strip()
            summary = str(payload.get('summary') or '').strip()
        else:
            self._draft_buffer = str(payload or '').strip()
        self.progress.hide_now()
        if not self._draft_buffer:
            show_warning(self, 'PengTools · SQL', '模型没有返回内容。' if self.language == 'zh' else 'Empty draft.')
            return
        if active_task == 'sql.rollback':
            zh = self.language == 'zh'
            if self._offer_apply_draft(
                self._draft_buffer,
                title='AI 回滚 SQL 草案' if zh else 'AI rollback SQL draft',
                hint=(
                    '确认后将写入下方「回滚 SQL」编辑区（导出全部时将直接采用此内容）；'
                    'UPDATE / DELETE / MODIFY 的升级前原值务必人工核对并补填。'
                    if zh else
                    'Apply writes to the Rollback SQL editor and will be used on export. Verify all pre-upgrade values.'
                ),
                confirm_label='写入回滚区' if zh else 'Apply rollback',
                warnings=warnings,
                risk_level=risk_level,
                summary=summary,
            ):
                self._updating_rollback_preview = True
                try:
                    self.rollback_preview.setPlainText(self._draft_buffer)
                finally:
                    self._updating_rollback_preview = False
                self._set_rollback_source('ai')
                # 同步刷新升级 SQL 与验证 SQL 预览，保持回滚区 AI 内容不被覆盖
                self._preview_package(force_rule_rollback=False)
                self.preview_tabs.setCurrentIndex(1)
                self._set_status_label(
                    self.status,
                    'AI 回滚已就绪' if zh else 'AI rollback ready',
                    'AI 回滚 SQL 已写入「回滚 SQL」页签，可继续编辑并直接导出',
                    max_chars=14,
                )
            return
        if self._offer_apply_draft(
            self._draft_buffer,
            warnings=warnings,
            risk_level=risk_level,
            summary=summary,
        ):
            self.input_sql.setPlainText(self._draft_buffer)
            self._set_status_label(
                self.status,
                '已应用草稿' if self.language == 'zh' else 'Draft applied',
                '内网模型草稿已写入输入框，请检查后再预览/导出',
                max_chars=12,
            )

    def _on_draft_failed(self, message, *, token: int | None = None):
        if token is not None and token != getattr(self, '_draft_token', None):
            return
        self.progress.fail(str(message or '草稿失败')[:40], token=token)
        show_error(self, 'PengTools · SQL', str(message or '草稿失败'))

    def _on_draft_finished(self):
        self._refresh_ai_draft_button()
        self._draft_worker = None

    def _offer_apply_draft(
        self,
        text,
        *,
        title=None,
        hint=None,
        confirm_label=None,
        warnings=(),
        risk_level: str = '',
        summary: str = '',
    ) -> bool:
        zh = self.language == 'zh'
        dialog = QDialog(self)
        dialog.setWindowTitle(title or ('SQL 草稿' if zh else 'SQL draft'))
        dialog.setModal(True)
        dialog.setMinimumSize(640, 440)
        root = QVBoxLayout(dialog)
        hint_lbl = QLabel(
            hint or ('确认后仅将下方已校验的纯 SQL 写入输入框；风险提示与警告仅在此处展示，不拼入 SQL。'
                     if zh else 'Apply writes only the validated SQL below; warnings are displayed separately.')
        )
        hint_lbl.setObjectName('field-hint')
        hint_lbl.setWordWrap(True)
        root.addWidget(hint_lbl)
        if summary:
            sum_lbl = QLabel(('摘要：' if zh else 'Summary: ') + summary)
            sum_lbl.setWordWrap(True)
            root.addWidget(sum_lbl)
        clean_warnings = [str(w).strip() for w in (warnings or ()) if str(w or '').strip()]
        if risk_level or clean_warnings:
            warn_lines: list[str] = []
            if risk_level:
                risk_map = {'read': '只读查询 (read)', 'write': '写入操作 (write)', 'ddl': '结构变更 (ddl)'}
                warn_lines.append(('风险分级：' if zh else 'Risk level: ') + (risk_map.get(risk_level, risk_level) if zh else risk_level))
            for item in clean_warnings:
                warn_lines.append(f'• {item}')
            warn_box = QLabel('\n'.join(warn_lines))
            warn_box.setObjectName('ops-warning')
            warn_box.setWordWrap(True)
            warn_box.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            root.addWidget(warn_box)
        editor = QPlainTextEdit()
        from ui.design_system import mono_font
        editor.setFont(mono_font())
        editor.setPlainText(text)
        editor.setReadOnly(True)
        root.addWidget(editor, 1)
        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = QPushButton('取消' if zh else 'Cancel')
        apply_button(cancel, 'secondary', compact=True)
        cancel.setDefault(True)
        cancel.clicked.connect(dialog.reject)
        apply_btn = QPushButton(confirm_label or ('应用草稿' if zh else 'Apply draft'))
        apply_button(apply_btn, 'primary', compact=True)
        apply_btn.clicked.connect(dialog.accept)
        buttons.addWidget(cancel)
        buttons.addWidget(apply_btn)
        root.addLayout(buttons)
        try:
            return dialog.exec() == QDialog.DialogCode.Accepted
        finally:
            dialog.deleteLater()

    def _analyze(self):
        sql, duplicates = self._prepared_sql()
        if not sql.strip():
            return
        kind = classify_sql_type(sql)
        warnings = validate_oracle_sql(sql)
        message = (
            f'{kind} · 提示 {len(warnings)} · 去重 {len(duplicates)}'
            if self.language == 'zh' else
            f'{kind} · {len(warnings)} issue(s) · {len(duplicates)} dup(s)'
        )
        tip = (
            f'{kind} · {len(warnings)} 个提示 · 已过滤 {len(duplicates)} 条重复 SQL'
            if self.language == 'zh' else
            f'{kind} · {len(warnings)} issue(s) · {len(duplicates)} duplicate(s) removed'
        )
        self._set_status_label(self.status, message, tip, max_chars=18)
        if warnings:
            self.validation_preview.setPlainText('\n'.join(warnings))
            self.preview_tabs.setCurrentIndex(2)

    def _validate_input(self, show_popup=False):
        sql = self.input_sql.toPlainText()
        if not sql.strip():
            return []
        issues = validate_oracle_sql_detailed(sql)
        zh = self.language == 'zh'
        errors = [item for item in issues if item['severity'] == 'error']
        lines = []
        for issue in issues:
            level = ('错误' if issue['severity'] == 'error' else '提醒') if zh else issue['severity'].upper()
            message = issue['message_zh' if zh else 'message_en']
            lines.append(f"[{level}] SQL {issue['statement']}: {message}")
        if lines:
            lines.append(
                '\n说明：这是离线轻量检查，不能替代 Oracle 数据库实际编译。'
                if zh else '\nNote: offline lightweight validation cannot replace Oracle compilation.'
            )
            self.validation_preview.setPlainText('\n'.join(lines))
            self.preview_tabs.setCurrentIndex(2)
            self._set_status_label(
                self.status,
                f'预检 错{len(errors)} 提{len(issues) - len(errors)}' if zh else f'Precheck {len(errors)}E/{len(issues) - len(errors)}W',
                f'语法预检：{len(errors)} 个错误，{len(issues) - len(errors)} 个提醒'
                if zh else f'Precheck: {len(errors)} error(s), {len(issues) - len(errors)} warning(s)',
                max_chars=16,
            )
        else:
            self._set_status_label(
                self.status,
                '预检通过' if zh else 'Precheck OK',
                'SQL 轻量语法预检通过' if zh else 'SQL lightweight precheck passed',
                max_chars=10,
            )
        if show_popup and errors:
            preview = '\n'.join(lines[:6])
            if len(errors) > 6:
                preview += f"\n... {'另有' if zh else 'plus'} {len(errors) - 6}"
            show_warning(
                self, 'PengTools · SQL',
                (f'发现可能不正确的 SQL：\n\n{preview}\n\n请修改后再生成脚本。'
                 if zh else f'Potential SQL errors found:\n\n{preview}\n\nFix them before generating scripts.'),
            )
        return issues

    def _preview_package(self, *_args, force_rule_rollback: bool = False):
        sql, duplicates = self._prepared_sql()
        system = self._get_system()
        if not sql.strip() or not system:
            return []
        overrides = None if force_rule_rollback else self._collect_rollback_overrides(sql)
        artifacts = build_sql_package(
            sql, system, self._env_name(), self._date_str(),
            rollback_overrides=overrides,
        )
        editors = {'upgrade': self.upgrade_preview, 'rollback': self.rollback_preview, 'validation': self.validation_preview}
        for kind, editor in editors.items():
            parts = []
            for artifact in artifacts:
                if artifact['kind'] == kind:
                    parts.append(f'===== {artifact["relative_path"]} =====\n{artifact["content"]}')
            if kind == 'rollback':
                self._updating_rollback_preview = True
                try:
                    editor.setPlainText('\n\n'.join(parts))
                finally:
                    self._updating_rollback_preview = False
            else:
                editor.setPlainText('\n\n'.join(parts))
        if force_rule_rollback:
            self._set_rollback_source('rule')
        self._set_status_label(
            self.status,
            f'预览 {len(artifacts)} · 去重 {len(duplicates)}' if self.language == 'zh' else f'Preview {len(artifacts)}; -{len(duplicates)} dup',
            f'已生成 {len(artifacts)} 个文件预览，过滤 {len(duplicates)} 条重复 SQL'
            if self.language == 'zh' else
            f'Previewed {len(artifacts)} files; removed {len(duplicates)} duplicate(s)',
            max_chars=16,
        )
        return artifacts

    def _export_package(self):
        sql, _ = self._prepared_sql()
        system = self._get_system()
        root = self.output_root.text().strip()
        if not sql.strip() or not system or not root:
            show_warning(self, 'PengTools', '请填写 SQL、系统和输出根目录。' if self.language == 'zh' else 'Enter SQL, system and output root.')
            return
        issues = self._validate_input(show_popup=False)
        errors = [item for item in issues if item['severity'] == 'error']
        if errors:
            zh = self.language == 'zh'
            if not confirm_action(
                self, 'PengTools · SQL',
                (f'轻量语法检查发现 {len(errors)} 个明确问题。复杂 Oracle 语法可能出现误报，是否仍然继续导出？'
                 if zh else
                 f'Lightweight validation found {len(errors)} error(s). Complex Oracle syntax may be a false positive. Export anyway?'),
                confirm_text='仍要导出' if zh else 'Export anyway',
                danger=False,
            ):
                return
        self._sync_form()
        rollback_overrides = self._collect_rollback_overrides(sql)
        self.export_btn.setEnabled(False)
        token = self.progress.start_busy('正在构建 SVN 交付矩阵…' if self.language == 'zh' else 'Building the SVN delivery matrix…')
        self._export_token = token
        self._export_worker = SqlExportWorker(
            root, sql, dict(system), self._env_name(), self._date_str(),
            rollback_overrides=rollback_overrides,
        )
        self._export_worker.token = token
        self._export_worker.completed.connect(lambda paths, t=token: self._on_export_completed(paths, token=t))
        self._export_worker.failed.connect(lambda msg, t=token: self._on_export_failed(msg, token=t))
        self._export_worker.finished.connect(self._on_export_finished)
        self._export_worker.start()

    def _on_export_completed(self, paths, *, token: int | None = None):
        if token is not None and token != getattr(self, '_export_token', None):
            return
        try:
            self._preview_package()
        except Exception:
            # 预览失败不吞掉导出成功态；仍结束 Loading
            pass
        self.progress.finish(
            f'已写出 {len(paths)} 个交付文件' if self.language == 'zh' else f'Wrote {len(paths)} delivery file(s)',
            token=token,
        )
        self._set_status_label(
            self.status,
            f'已导出 {len(paths)} 个' if self.language == 'zh' else f'Exported {len(paths)}',
            f'已导出 {len(paths)} 个文件' if self.language == 'zh' else f'Exported {len(paths)} files',
            max_chars=12,
        )
        self.task_completed.emit()
        show_success(
            self, 'PengTools',
            ('文件已整理到：\n' if self.language == 'zh' else 'Files exported to:\n')
            + os.path.join(self.output_root.text().strip(), self._date_str())
        )

    def _on_export_failed(self, message, *, token: int | None = None):
        if token is not None and token != getattr(self, '_export_token', None):
            return
        self.progress.fail('导出失败，请检查路径' if self.language == 'zh' else 'Export failed; check the path', token=token)
        show_error(self, 'PengTools', message)

    def _on_export_finished(self):
        self.export_btn.setEnabled(True)
        if self._export_worker:
            self._export_worker.deleteLater()
            self._export_worker = None

    def refresh_config(self):
        self._systems = load_systems()
        self._load_systems()
