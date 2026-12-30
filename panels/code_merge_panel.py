# -*- coding: utf-8 -*-
"""交付管理 → SVN 合并（简化版三输入页面，Stage 3B 写入仍保持禁用）。

设计原则：
- 页面仅保留 3 个输入：本地目标目录（自动读取对应 SVN 地址）、开发分支地址、提交版本号（手输或日志勾选双向同步）；
- 移除项目配置、环境配置、合并方向配置、分支前缀白名单与独立模型配置弹窗；
- 保留后台全部安全保护：同仓/谱系校验、自动方向防错（PROD/TAG/明显反向直接拦截，特殊分支名由用户确认）、
  原有逻辑保护提示（即使 SVN 零冲突）、混合拆分原始块、历史回退确认、配置裁决与中断恢复/精准回滚；
- 普通无冲突合并预览不调用 AI；仅在需协助冲突时复用全局 `active_model_id` -> 本机模型 -> 获准内网模型（严格通道）；
- 独立安全复核通过前，Stage 3B 实际合并写入按钮始终保持禁用。
"""

from __future__ import annotations

import os
import weakref
from typing import Callable

from PyQt6.QtCore import QSignalBlocker, Qt, QThread, pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

try:
    from PyQt6.sip import isdeleted as _sip_isdeleted
except ImportError:
    try:
        import sip
        _sip_isdeleted = sip.isdeleted
    except ImportError:
        _sip_isdeleted = None

from tools.code_merge import (
    AiConflictProposal,
    CONFIRMABLE_LOGIC_RISK_CODES,
    CodeMergeSvnError,
    ConfigTriageItem,
    ConflictResolutionItem,
    MergeExecutionError,
    MergeSelectionSession,
    NON_CONFIRMABLE_LOGIC_RISK_CODES,
    STAGE3B_EXECUTION_ENABLED,
    Stage1PreflightReport,
    Stage2AnalysisReport,
    Stage2ScanCache,
    SvnCancelToken,
    SvnLogEntry,
    TaskRecoveryReport,
    activate_manual_takeover,
    apply_ai_conflict_proposal,
    canonical_svn_url,
    create_task_journal_from_stage2,
    decode_preview_bytes,
    execute_precise_rollback,
    finalize_batch_after_conflicts,
    generate_ai_conflict_proposal,
    get_client_info,
    get_log,
    get_revision_diff_bytes,
    get_working_copy_snapshot,
    inspect_task_recovery,
    is_stage3b_execution_enabled,
    list_unresolved_conflicts_for_batch,
    normalize_svn_url,
    parse_revision_text,
    redact_config_diff_lines,
    redact_model_text,
    redact_sensitive_text,
    resolve_auto_merge_model,
    run_merge_task_batches,
    run_stage2_readonly_analysis,
    run_zero_config_preflight,
)
from ui.confirm_dialog import confirm_action, show_error, show_warning
from ui.design_system import apply_button, mono_font
from ui.dialog_buttons import clamp_dialog_geometry
from ui.file_dialog import get_existing_directory
from ui.splitter_prefs import install_splitter_prefs
from ui.theme_manager import ThemeManager

# 防止面板在后台只读 SVN 线程完成前被销毁引发 QThread 崩溃
_ACTIVE_MERGE_WORKERS: set[QThread] = set()
_DEFAULT_LOG_PAGE_SIZE = 50


def _is_alive(obj: object | None) -> bool:
    if obj is None:
        return False
    if _sip_isdeleted is not None:
        try:
            return not bool(_sip_isdeleted(obj))
        except Exception:
            return False
    return True


def _cleanup_all_workers_on_quit() -> None:
    for worker in list(_ACTIVE_MERGE_WORKERS):
        if _is_alive(worker):
            try:
                cancel_fn = getattr(worker, 'cancel', None)
                if callable(cancel_fn):
                    cancel_fn()
                if worker.isRunning():
                    worker.wait(4000)
            except Exception:
                pass
        _ACTIVE_MERGE_WORKERS.discard(worker)


_QUIT_HOOK_INSTALLED = False


def _ensure_quit_hook() -> None:
    global _QUIT_HOOK_INSTALLED
    if _QUIT_HOOK_INSTALLED:
        return
    app = QApplication.instance()
    if app is not None:
        app.aboutToQuit.connect(_cleanup_all_workers_on_quit)
        _QUIT_HOOK_INSTALLED = True


class _ReadOnlyTaskWorker(QThread):
    """在后台线程执行只读 SVN 查询或预览分析，并支持协同取消。"""

    succeeded = pyqtSignal(int, object)
    failed = pyqtSignal(int, str)

    def __init__(self, req_id: int, fn: Callable[[SvnCancelToken], object], parent: QWidget | None = None):
        super().__init__(parent)
        self._req_id = req_id
        self._fn = fn
        self._cancel_token = SvnCancelToken()

    def cancel(self) -> None:
        self._cancel_token.cancel()

    def run(self) -> None:
        try:
            if self._cancel_token.cancelled:
                return
            result = self._fn(self._cancel_token)
            if not self._cancel_token.cancelled:
                self.succeeded.emit(self._req_id, result)
        except Exception as exc:
            if not self._cancel_token.cancelled:
                self.failed.emit(self._req_id, redact_sensitive_text(str(exc)))


def _format_svn_date(raw_iso: str) -> str:
    text = str(raw_iso or '').strip()
    if not text:
        return ''
    return text.replace('T', ' ')[:19]


def _branch_short_label(url_or_rel: str, fallback: str = '分支') -> str:
    clean = str(url_or_rel or '').strip().rstrip('/')
    if not clean:
        return fallback
    return clean.rsplit('/', 1)[-1] or fallback


class _ConfigHunkSelectDialog(QDialog):
    """仅允许勾选配置文件中纯新增（add_only）差异块的受控选择对话框。"""

    def __init__(self, item: ConfigTriageItem, preselected: tuple[str, ...] = (), parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle(f'选择纯新增配置项 - r{item.revision} {item.relative_path}')
        self.resize(740, 480)
        self._item = item
        self._selected_hunk_ids: tuple[str, ...] = ()
        self._preselected = set(preselected)
        self._build_ui()
        clamp_dialog_geometry(self, 740, 480)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)

        tip = QLabel(
            '安全约束：仅「纯新增键/行」允许单独勾选合入；任何涉及环境地址、凭据、修改或删除既有配置的差异块已锁定禁用，'
            '请先勾选拟保留的新增项后再确认。',
            self,
        )
        tip.setWordWrap(True)
        root.addWidget(tip)

        splitter = QSplitter(Qt.Orientation.Vertical, self)
        self.tree = QTreeWidget(splitter)
        self.tree.setHeaderLabels(['合入', '差异块编号', '变更类型', '说明'])
        self.tree.setRootIsDecorated(False)
        self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.header().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.tree.header().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.tree.itemSelectionChanged.connect(self._on_selected)

        kind_labels = {
            'add_only': '纯新增（可选）',
            'modify_or_delete': '修改/删除（禁止单选）',
            'mixed_env_and_add': '含环境值/混合（禁止单选）',
        }
        previews_map = dict(self._item.hunk_previews)
        for hid in self._item.hunk_ids:
            kind = self._item.kind_of_hunk(hid)
            allow = (kind == 'add_only')
            node = QTreeWidgetItem([
                '',
                hid,
                kind_labels.get(kind, kind),
                '确认后仅应用该纯新增块，其余块保留目标原状' if allow else '须保留目标配置或人工审阅后处理',
            ])
            if allow:
                node.setFlags(node.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                node.setCheckState(0, Qt.CheckState.Checked if hid in self._preselected else Qt.CheckState.Unchecked)
            else:
                node.setFlags((node.flags() & ~Qt.ItemFlag.ItemIsUserCheckable) & ~Qt.ItemFlag.ItemIsEnabled)
                node.setCheckState(0, Qt.CheckState.Unchecked)
            node.setData(0, Qt.ItemDataRole.UserRole, (hid, allow, previews_map.get(hid, '')))
            self.tree.addTopLevelItem(node)

        self.preview = QPlainTextEdit(splitter)
        self.preview.setReadOnly(True)
        self.preview.setFont(mono_font())
        self.preview.setPlaceholderText('点击上方差异块查看脱敏预览…')
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)
        root.addWidget(splitter, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_ok = QPushButton('确认所选新增项', self)
        apply_button(btn_ok, 'primary')
        btn_ok.clicked.connect(self._on_confirm)
        btn_cancel = QPushButton('取消', self)
        apply_button(btn_cancel, 'ghost')
        btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(btn_ok)
        btn_row.addWidget(btn_cancel)
        root.addLayout(btn_row)

        if self.tree.topLevelItemCount() > 0:
            self.tree.setCurrentItem(self.tree.topLevelItem(0))

    def _on_selected(self) -> None:
        item = self.tree.currentItem()
        if item is None:
            return
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if data:
            self.preview.setPlainText(str(data[2] or '（无预览）'))

    def _on_confirm(self) -> None:
        chosen: list[str] = []
        for idx in range(self.tree.topLevelItemCount()):
            node = self.tree.topLevelItem(idx)
            if node is None:
                continue
            data = node.data(0, Qt.ItemDataRole.UserRole)
            if not data:
                continue
            hid, allow, _prev = data
            if allow and node.checkState(0) == Qt.CheckState.Checked:
                chosen.append(hid)
        if not chosen:
            show_warning(self, '未选择纯新增项', '请至少勾选一条「纯新增」配置差异块，或取消并改选「保留目标配置」。')
            return
        self._selected_hunk_ids = tuple(chosen)
        self.accept()

    def selected_hunk_ids(self) -> tuple[str, ...]:
        return self._selected_hunk_ids


class CodeMergePanel(QWidget):
    """交付管理 → SVN 合并（三输入简化版，默认零配置，后台保留完整安全与回滚保护）。"""

    def __init__(self, language: str = 'zh', parent: QWidget | None = None):
        super().__init__(parent)
        self.language = language
        self._session = MergeSelectionSession()
        self._diff_cache: dict[tuple[str, str, int], tuple[str, str]] = {}
        self._populating_table = False
        self._populating_preview = False
        self._preview_running = False
        self._merge_running = False
        self._target_req_id = 0
        self._log_req_id = 0
        self._diff_req_id = 0
        self._preview_req_id = 0
        self._merge_req_id = 0
        self._preview_revision: int | None = None
        self._preview_source_url: str = ''
        self._detected_target_url: str = ''
        self._detected_target_rev: int | None = None
        self._detected_target_ok: bool = False
        self._invalid_rev_tokens: list[str] = []
        self._last_recovery_report: TaskRecoveryReport | None = None
        self._tasks_dir: str | None = None
        self._model_catalog_loader: Callable[[], dict] | None = None
        self._model_resolver: Callable | None = None
        self._liveness_checker = None
        self._config_combos: dict[str, QComboBox] = {}
        self._config_items: dict[str, ConfigTriageItem] = {}
        self._active_workers: list[_ReadOnlyTaskWorker] = []
        self._slot_workers: dict[str, _ReadOnlyTaskWorker | None] = {
            'target': None,
            'log': None,
            'diff': None,
            'preview': None,
            'merge': None,
        }

        _ensure_quit_hook()
        self._build_ui()
        self._detect_client_version()
        self._refresh_action_bar()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(10)

        # 1. 顶部三输入卡片（无项目/方向/前缀/UUID/独立模型配置）
        top_card = QFrame(self)
        top_card.setObjectName('ds-card')
        top_layout = QVBoxLayout(top_card)
        top_layout.setContentsMargins(14, 12, 14, 12)
        top_layout.setSpacing(8)

        # 输入 1：本地目标目录
        row_wc = QHBoxLayout()
        row_wc.setSpacing(10)
        lbl_wc = QLabel('本地目标目录', self)
        lbl_wc.setFixedWidth(92)
        row_wc.addWidget(lbl_wc)
        self.input_target_wc = QLineEdit(self)
        self.input_target_wc.setPlaceholderText('选择本地 INT / SIT / UAT / UTA 等测试分支工作副本目录')
        self.input_target_wc.textChanged.connect(self._on_target_wc_edited)
        row_wc.addWidget(self.input_target_wc, 1)
        self.btn_browse_target_wc = QPushButton('选择目录', self)
        apply_button(self.btn_browse_target_wc, 'secondary')
        self.btn_browse_target_wc.clicked.connect(self._on_browse_target_wc)
        row_wc.addWidget(self.btn_browse_target_wc)
        top_layout.addLayout(row_wc)

        # 目标自动识别信息行（只读）
        row_wc_info = QHBoxLayout()
        row_wc_info.setSpacing(10)
        spacer_info = QLabel('', self)
        spacer_info.setFixedWidth(92)
        row_wc_info.addWidget(spacer_info)
        self.label_target_info = QLabel('尚未选择本地目标目录（选择后自动识别 SVN 地址与未完成任务）', self)
        self.label_target_info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.label_target_info.setWordWrap(True)
        row_wc_info.addWidget(self.label_target_info, 1)
        self.label_svn_client = QLabel('SVN 检测中…', self)
        row_wc_info.addWidget(self.label_svn_client, 0)
        top_layout.addLayout(row_wc_info)

        # 输入 2：开发分支地址
        row_src = QHBoxLayout()
        row_src.setSpacing(10)
        lbl_src = QLabel('开发分支地址', self)
        lbl_src.setFixedWidth(92)
        row_src.addWidget(lbl_src)
        self.input_source_url = QLineEdit(self)
        self.input_source_url.setPlaceholderText('粘贴完整开发分支 SVN 地址（如 svn://.../branches/DEV-xxx，无需本地检出）')
        self.input_source_url.textChanged.connect(self._on_source_url_edited)
        self.input_source_url.returnPressed.connect(self._on_load_logs_clicked)
        row_src.addWidget(self.input_source_url, 1)
        top_layout.addLayout(row_src)

        # 输入 3：提交版本号 + 查看SVN日志
        row_rev = QHBoxLayout()
        row_rev.setSpacing(10)
        lbl_rev = QLabel('提交版本号', self)
        lbl_rev.setFixedWidth(92)
        row_rev.addWidget(lbl_rev)
        self.input_revisions = QLineEdit(self)
        self.input_revisions.setPlaceholderText('直接输入如 103,105,108，或点击右侧从 SVN 日志勾选（初始为空）')
        self.input_revisions.textChanged.connect(self._on_revisions_text_edited)
        row_rev.addWidget(self.input_revisions, 1)
        self.btn_load_logs = QPushButton('查看SVN日志', self)
        apply_button(self.btn_load_logs, 'secondary')
        self.btn_load_logs.clicked.connect(self._on_load_logs_clicked)
        row_rev.addWidget(self.btn_load_logs)
        top_layout.addLayout(row_rev)

        root.addWidget(top_card, 0)

        # 1.5 按需出现的未完成任务恢复条（正常干净目录隐藏，避免增加操作负担）
        self.recovery_banner = QFrame(self)
        self.recovery_banner.setObjectName('ds-card')
        rec_layout = QHBoxLayout(self.recovery_banner)
        rec_layout.setContentsMargins(12, 8, 12, 8)
        rec_layout.setSpacing(10)
        self.label_recovery_hint = QLabel('', self)
        self.label_recovery_hint.setWordWrap(True)
        rec_layout.addWidget(self.label_recovery_hint, 1)
        self.btn_recovery_rollback = QPushButton('查看现场 / 精准回滚', self)
        apply_button(self.btn_recovery_rollback, 'secondary')
        self.btn_recovery_rollback.clicked.connect(self._on_open_recovery_rollback)
        rec_layout.addWidget(self.btn_recovery_rollback)
        self.recovery_banner.setVisible(False)
        root.addWidget(self.recovery_banner, 0)

        # 2. 中部主工作区（3 个简洁页签：SVN 日志 / 合并预览 / 风险与说明）
        self.detail_tabs = QTabWidget(self)

        # Tab 1: SVN 日志（筛选 + 多选 + 差异预览）
        log_tab = QWidget(self)
        log_layout = QVBoxLayout(log_tab)
        log_layout.setContentsMargins(10, 10, 10, 10)
        log_layout.setSpacing(8)

        self.log_splitter = QSplitter(Qt.Orientation.Horizontal, log_tab)
        self.log_splitter.setChildrenCollapsible(False)

        left_pane = QWidget(self.log_splitter)
        left_layout = QVBoxLayout(left_pane)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(6)

        filter_row = QHBoxLayout()
        filter_row.setSpacing(6)
        self.input_filter_kw = QLineEdit(left_pane)
        self.input_filter_kw.setPlaceholderText('筛选：需求号 / 修订号 / 关键字 / 路径（仅改变显示）')
        self.input_filter_kw.textChanged.connect(self._on_filter_changed)
        filter_row.addWidget(self.input_filter_kw, 2)
        self.input_filter_author = QLineEdit(left_pane)
        self.input_filter_author.setPlaceholderText('提交人')
        self.input_filter_author.setMaximumWidth(100)
        self.input_filter_author.textChanged.connect(self._on_filter_changed)
        filter_row.addWidget(self.input_filter_author)
        self.input_filter_from = QLineEdit(left_pane)
        self.input_filter_from.setPlaceholderText('起始 YYYY-MM-DD')
        self.input_filter_from.setMaximumWidth(116)
        self.input_filter_from.textChanged.connect(self._on_filter_changed)
        filter_row.addWidget(self.input_filter_from)
        self.input_filter_to = QLineEdit(left_pane)
        self.input_filter_to.setPlaceholderText('截止 YYYY-MM-DD')
        self.input_filter_to.setMaximumWidth(116)
        self.input_filter_to.textChanged.connect(self._on_filter_changed)
        filter_row.addWidget(self.input_filter_to)
        self.btn_reset_filter = QPushButton('重置', left_pane)
        apply_button(self.btn_reset_filter, 'ghost')
        self.btn_reset_filter.clicked.connect(self._on_reset_filter)
        filter_row.addWidget(self.btn_reset_filter)
        left_layout.addLayout(filter_row)

        self.log_table = QTableWidget(0, 6, left_pane)
        self.log_table.setHorizontalHeaderLabels(['选版', '修订号', '作者', '时间', '提交说明', '变更位置'])
        self.log_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.log_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.log_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.log_table.verticalHeader().setVisible(False)
        self.log_table.setAlternatingRowColors(True)
        hdr = self.log_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.Interactive)
        self.log_table.setColumnWidth(5, 180)
        self.log_table.itemChanged.connect(self._on_log_item_changed)
        self.log_table.itemSelectionChanged.connect(self._on_log_row_selected)
        left_layout.addWidget(self.log_table, 1)

        left_footer = QHBoxLayout()
        left_footer.setSpacing(8)
        self.label_log_stats = QLabel('未加载开发分支日志（新任务默认零勾选）', left_pane)
        left_footer.addWidget(self.label_log_stats, 1)
        self.btn_load_more = QPushButton('加载更多日志', left_pane)
        apply_button(self.btn_load_more, 'secondary')
        self.btn_load_more.setEnabled(False)
        self.btn_load_more.clicked.connect(self._on_load_more_logs)
        left_footer.addWidget(self.btn_load_more)
        self.btn_clear_selection = QPushButton('清空选择', left_pane)
        apply_button(self.btn_clear_selection, 'ghost')
        self.btn_clear_selection.setEnabled(False)
        self.btn_clear_selection.clicked.connect(self._on_clear_selection)
        left_footer.addWidget(self.btn_clear_selection)
        left_layout.addLayout(left_footer)

        right_diff = QWidget(self.log_splitter)
        rd_layout = QVBoxLayout(right_diff)
        rd_layout.setContentsMargins(0, 0, 0, 0)
        rd_layout.setSpacing(6)
        self.label_preview_header = QLabel('点击左侧日志行查看变更文件与原始差异（点击不会改变勾选）', right_diff)
        self.label_preview_header.setWordWrap(True)
        rd_layout.addWidget(self.label_preview_header)
        diff_split = QSplitter(Qt.Orientation.Vertical, right_diff)
        self.changed_paths_tree = QTreeWidget(diff_split)
        self.changed_paths_tree.setHeaderLabels(['动作', '变更路径', '类型', '来源 / 标记'])
        self.changed_paths_tree.setRootIsDecorated(False)
        self.changed_paths_tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.changed_paths_tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.changed_paths_tree.header().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.changed_paths_tree.header().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.diff_viewer = QPlainTextEdit(diff_split)
        self.diff_viewer.setReadOnly(True)
        self.diff_viewer.setFont(mono_font())
        self.diff_viewer.setPlaceholderText('此处展示选中日志行的只读原始统一差异…')
        diff_split.setStretchFactor(0, 1)
        diff_split.setStretchFactor(1, 2)
        rd_layout.addWidget(diff_split, 1)

        self.log_splitter.setStretchFactor(0, 5)
        self.log_splitter.setStretchFactor(1, 4)
        install_splitter_prefs(
            self.log_splitter,
            page_id='code_merge',
            tab_id='simple_logs',
            defaults=[580, 420],
            min_sizes=[360, 300],
            accessible_name='SVN 日志与差异分隔条',
        )
        log_layout.addWidget(self.log_splitter, 1)
        self.detail_tabs.addTab(log_tab, 'SVN 日志与差异')

        # Tab 2: 合并预览（清单汇总 + 差异块 / 回退确认 / 依赖与配置取舍）
        preview_tab = QWidget(self)
        pv_layout = QVBoxLayout(preview_tab)
        pv_layout.setContentsMargins(10, 10, 10, 10)
        pv_layout.setSpacing(8)

        self.preview_summary_view = QPlainTextEdit(preview_tab)
        self.preview_summary_view.setReadOnly(True)
        self.preview_summary_view.setFont(mono_font())
        self.preview_summary_view.setMaximumHeight(115)
        self.preview_summary_view.setPlaceholderText(
            '填写本地目标目录、开发分支地址与提交版本号后，点击「预览合并」自动完成检查（不修改任何文件）。'
        )
        pv_layout.addWidget(self.preview_summary_view)

        self.preview_subtabs = QTabWidget(preview_tab)

        # Sub-tab 2.1: 差异块与混合拆分
        hunk_page = QWidget(self.preview_subtabs)
        hp_layout = QVBoxLayout(hunk_page)
        hp_layout.setContentsMargins(6, 6, 6, 6)
        hunk_split = QSplitter(Qt.Orientation.Vertical, hunk_page)
        self.stage2_hunks_tree = QTreeWidget(hunk_split)
        self.stage2_hunks_tree.setHeaderLabels(['合入', '差异块编号', '匹配状态', '说明'])
        self.stage2_hunks_tree.setRootIsDecorated(False)
        self.stage2_hunks_tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.stage2_hunks_tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.stage2_hunks_tree.header().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.stage2_hunks_tree.header().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.stage2_hunks_tree.itemChanged.connect(self._on_hunk_item_changed)
        self.stage2_hunks_tree.itemSelectionChanged.connect(self._on_hunk_selected)
        self.stage2_hunk_preview = QPlainTextEdit(hunk_split)
        self.stage2_hunk_preview.setReadOnly(True)
        self.stage2_hunk_preview.setFont(mono_font())
        self.stage2_hunk_preview.setPlaceholderText('点击上方原始差异块查看精确改动（不模糊匹配）…')
        hunk_split.setStretchFactor(0, 1)
        hunk_split.setStretchFactor(1, 1)
        hp_layout.addWidget(hunk_split, 1)
        self.preview_subtabs.addTab(hunk_page, '差异块清单')

        # Sub-tab 2.2: 已合入与回退确认
        hist_page = QWidget(self.preview_subtabs)
        hi_layout = QVBoxLayout(hist_page)
        hi_layout.setContentsMargins(6, 6, 6, 6)
        hist_split = QSplitter(Qt.Orientation.Vertical, hist_page)
        self.stage2_history_tree = QTreeWidget(hist_split)
        self.stage2_history_tree.setHeaderLabels(['确认恢复', '修订号', '状态', '合并/回退记录', '说明'])
        self.stage2_history_tree.setRootIsDecorated(False)
        self.stage2_history_tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.stage2_history_tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.stage2_history_tree.header().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.stage2_history_tree.header().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.stage2_history_tree.header().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.stage2_history_tree.itemChanged.connect(self._on_history_item_changed)
        self.stage2_history_tree.itemSelectionChanged.connect(self._on_history_selected)
        self.stage2_history_preview = QPlainTextEdit(hist_split)
        self.stage2_history_preview.setReadOnly(True)
        self.stage2_history_preview.setFont(mono_font())
        self.stage2_history_preview.setPlaceholderText('点击上方修订查看已保留 / 已撤回 / 缺失 / 待核实块明细…')
        hist_split.setStretchFactor(0, 3)
        hist_split.setStretchFactor(1, 2)
        hi_layout.addWidget(hist_split, 1)
        self.preview_subtabs.addTab(hist_page, '已合入与回退')

        # Sub-tab 2.3: 依赖预警与配置取舍
        dep_page = QWidget(self.preview_subtabs)
        dp_layout = QVBoxLayout(dep_page)
        dp_layout.setContentsMargins(6, 6, 6, 6)
        dep_split = QSplitter(Qt.Orientation.Vertical, dep_page)
        self.stage2_dep_tree = QTreeWidget(dep_split)
        self.stage2_dep_tree.setHeaderLabels(['确认 / 处理方式', '分级', '符号 / 配置', '位置', '说明与证据'])
        self.stage2_dep_tree.setRootIsDecorated(False)
        self.stage2_dep_tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.stage2_dep_tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.stage2_dep_tree.header().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.stage2_dep_tree.header().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.stage2_dep_tree.header().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.stage2_dep_tree.itemChanged.connect(self._on_dep_item_changed)
        self.stage2_dep_tree.itemSelectionChanged.connect(self._on_dep_selected)
        self.stage2_detail_preview = QPlainTextEdit(dep_split)
        self.stage2_detail_preview.setReadOnly(True)
        self.stage2_detail_preview.setFont(mono_font())
        self.stage2_detail_preview.setPlaceholderText('点击上方配置项查看脱敏差异预览…')
        dep_split.setStretchFactor(0, 3)
        dep_split.setStretchFactor(1, 2)
        dp_layout.addWidget(dep_split, 1)
        self.preview_subtabs.addTab(dep_page, '依赖与配置')

        pv_layout.addWidget(self.preview_subtabs, 1)
        self.detail_tabs.addTab(preview_tab, '合并预览')

        # Tab 3: 风险与校验（原有逻辑保护提示 + 自动方向校验 + AI 模型状态）
        risk_tab = QWidget(self)
        rk_layout = QVBoxLayout(risk_tab)
        rk_layout.setContentsMargins(10, 10, 10, 10)
        rk_layout.setSpacing(8)
        rk_hdr = QHBoxLayout()
        rk_hdr.setSpacing(8)
        self.label_model_status = QLabel(
            'AI 协助策略：普通无冲突合并不调用 AI；仅在冲突时复用默认内网/本机模型（无可用模型则转人工）。',
            self,
        )
        self.label_model_status.setWordWrap(True)
        rk_hdr.addWidget(self.label_model_status, 1)
        self.btn_continue_scan = QPushButton('继续核查剩余范围', self)
        apply_button(self.btn_continue_scan, 'secondary')
        self.btn_continue_scan.setVisible(False)
        self.btn_continue_scan.setEnabled(False)
        self.btn_continue_scan.clicked.connect(self._on_continue_scan_clicked)
        rk_hdr.addWidget(self.btn_continue_scan)
        rk_layout.addLayout(rk_hdr)

        self.risk_tree = QTreeWidget(risk_tab)
        self.risk_tree.setHeaderLabels(['级别', '类型', '提示（优先保护目标分支原有逻辑）', '位置 / 明细'])
        self.risk_tree.setRootIsDecorated(False)
        self.risk_tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.risk_tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.risk_tree.header().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.risk_tree.header().setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        self.risk_tree.setColumnWidth(3, 240)
        self.risk_tree.itemChanged.connect(self._on_risk_item_changed)
        rk_layout.addWidget(self.risk_tree, 1)
        self.detail_tabs.addTab(risk_tab, '风险与校验')

        root.addWidget(self.detail_tabs, 1)

        # 3. 底部常驻摘要 + [预览合并] [开始合并]
        bottom_card = QFrame(self)
        bottom_card.setObjectName('ds-card')
        bottom_layout = QHBoxLayout(bottom_card)
        bottom_layout.setContentsMargins(14, 10, 14, 10)
        bottom_layout.setSpacing(12)

        status_col = QVBoxLayout()
        status_col.setSpacing(3)
        self.label_direction_summary = QLabel('请填写本地目标目录、开发分支地址与提交版本号', self)
        self.label_direction_summary.setWordWrap(True)
        self.label_gate_reason = QLabel('', self)
        self.label_gate_reason.setWordWrap(True)
        self.chk_confirm_direction = QCheckBox('我已核对上述实际源地址与目标地址，确认本次合并方向', self)
        self.chk_confirm_direction.setVisible(False)
        self.chk_confirm_direction.toggled.connect(self._on_direction_confirm_toggled)
        status_col.addWidget(self.label_direction_summary)
        status_col.addWidget(self.label_gate_reason)
        status_col.addWidget(self.chk_confirm_direction)
        bottom_layout.addLayout(status_col, 1)

        self.btn_preview_merge = QPushButton('预览合并', self)
        apply_button(self.btn_preview_merge, 'primary')
        self.btn_preview_merge.clicked.connect(self._on_preview_merge_clicked)
        bottom_layout.addWidget(self.btn_preview_merge)

        self.btn_start_merge = QPushButton('开始合并', self)
        apply_button(self.btn_start_merge, 'secondary')
        self.btn_start_merge.setEnabled(False)
        self.btn_start_merge.clicked.connect(self._on_start_merge_clicked)
        self.btn_start_merge.setToolTip(
            'Stage 3B 实际合并写入与冲突 AI 确认应用统一受 STAGE3B_EXECUTION_ENABLED 开关门控。'
        )
        bottom_layout.addWidget(self.btn_start_merge)

        root.addWidget(bottom_card, 0)

    def _cancel_slot_worker(self, slot: str) -> None:
        old = self._slot_workers.get(slot)
        if old is not None:
            old.cancel()
            self._slot_workers[slot] = None

    def _start_worker(
        self,
        slot: str,
        req_id: int,
        fn: Callable[[SvnCancelToken], object],
        on_ok: Callable[[int, object], None],
        on_err: Callable[[int, str], None],
    ) -> None:
        self._cancel_slot_worker(slot)
        worker = _ReadOnlyTaskWorker(req_id, fn, parent=None)
        self._slot_workers[slot] = worker
        self._active_workers.append(worker)
        _ACTIVE_MERGE_WORKERS.add(worker)
        self_ref = weakref.ref(self)

        def _safe_ok(done_id: int, payload: object) -> None:
            panel = self_ref()
            if panel is not None and _is_alive(panel):
                on_ok(done_id, payload)

        def _safe_err(done_id: int, err_msg: str) -> None:
            panel = self_ref()
            if panel is not None and _is_alive(panel):
                on_err(done_id, err_msg)

        def _cleanup() -> None:
            _ACTIVE_MERGE_WORKERS.discard(worker)
            panel = self_ref()
            if panel is not None and _is_alive(panel):
                if panel._slot_workers.get(slot) is worker:
                    panel._slot_workers[slot] = None
                if worker in panel._active_workers:
                    panel._active_workers.remove(worker)
            worker.deleteLater()

        worker.succeeded.connect(_safe_ok)
        worker.failed.connect(_safe_err)
        worker.finished.connect(_cleanup)
        worker.start()

    def _detect_client_version(self) -> None:
        try:
            info = get_client_info()
            self.label_svn_client.setText(f'SVN {info.version}')
            self.label_svn_client.setToolTip(info.binary_path)
        except CodeMergeSvnError as exc:
            self.label_svn_client.setText('SVN 不可用')
            self.label_svn_client.setToolTip(str(exc))

    def _invalidate_preview_only(self, *, preserve_exclusions: bool = False) -> None:
        self._preview_req_id += 1
        self._preview_running = False
        self._cancel_slot_worker('preview')
        self._session.set_preflight_report(None, preserve_exclusions=preserve_exclusions)
        self._render_preview_and_risks(None, None)
        self.btn_preview_merge.setEnabled(True)
        self.btn_continue_scan.setVisible(False)
        self.btn_continue_scan.setEnabled(False)

    def _on_browse_target_wc(self) -> None:
        chosen = get_existing_directory(self, '选择本地测试分支目录（INT / SIT / UAT / UTA）', self.input_target_wc.text())
        if chosen:
            self.input_target_wc.setText(chosen)

    def _on_target_wc_edited(self, text: str) -> None:
        wc_path = text.strip()
        if wc_path == self._session.target_wc_path:
            return
        self._detected_target_url = ''
        self._detected_target_rev = None
        self._detected_target_ok = False
        self._last_recovery_report = None
        self.recovery_banner.setVisible(False)
        self._log_req_id += 1
        self._diff_req_id += 1
        self._cancel_slot_worker('log')
        self._cancel_slot_worker('diff')
        self.btn_load_logs.setEnabled(True)
        self.btn_load_more.setEnabled(self._session.has_more_logs)
        self._invalidate_preview_only()
        self._session.set_direction_confirmed('', '', False)
        self._session.clear_selection()
        rev_blocker = QSignalBlocker(self.input_revisions)
        self.input_revisions.clear()
        del rev_blocker
        self._invalid_rev_tokens = []
        self._sync_log_checkboxes_from_session()
        self._session.target_wc_path = wc_path
        self._session.target_url = ''
        self._target_req_id += 1
        self._cancel_slot_worker('target')
        if not wc_path:
            self.label_target_info.setText('尚未选择本地目标目录（选择后自动识别 SVN 地址与未完成任务）')
            self._refresh_action_bar()
            return
        if not os.path.isdir(wc_path):
            self.label_target_info.setText('目标目录不存在，请重新选择有效的本地 SVN 工作副本目录。')
            self._refresh_action_bar()
            return

        self.label_target_info.setText('正在识别目标工作副本对应的 SVN 地址与状态…')
        req_id = self._target_req_id
        tasks_dir = self._tasks_dir
        liveness_checker = self._liveness_checker

        def _work(cancel_token: SvnCancelToken):
            snap = get_working_copy_snapshot(wc_path, check_remote=False, cancel_token=cancel_token)
            recovery = None
            try:
                recovery = inspect_task_recovery(
                    wc_path,
                    tasks_dir=tasks_dir,
                    process_liveness_checker=liveness_checker,
                    cancel_token=cancel_token,
                )
            except Exception:
                recovery = None
            return snap, recovery

        def _ok(done_id: int, payload: object) -> None:
            if done_id != self._target_req_id:
                return
            snap, recovery = payload  # type: ignore[misc]
            self._detected_target_url = snap.info.url
            self._detected_target_rev = int(snap.info.revision)
            self._detected_target_ok = True
            self._session.target_url = snap.info.url
            state_bits = [f'本地 r{snap.info.revision}']
            state_bits.append('有未提交修改' if snap.has_local_changes else '干净')
            if snap.has_conflicts:
                state_bits.append('存在冲突')
            self.label_target_info.setText(f'目标 SVN：{snap.info.url}（{"，".join(state_bits)}）')
            self._update_recovery_banner(recovery)
            self._refresh_action_bar()

        def _err(done_id: int, err_msg: str) -> None:
            if done_id != self._target_req_id:
                return
            self._detected_target_ok = False
            self.label_target_info.setText(f'无法识别 SVN 工作副本：{err_msg}')
            self._refresh_action_bar()

        self._start_worker('target', req_id, _work, _ok, _err)

    def _update_recovery_banner(self, report: TaskRecoveryReport | None) -> None:
        self._last_recovery_report = report
        if report is None or not report.has_task:
            self.recovery_banner.setVisible(False)
            return
        has_issue = (
            report.journal_corrupted
            or report.index_corrupted
            or report.has_unrecorded_batch
            or report.has_failed_or_conflict_batch
            or report.has_interrupted_rollback
            or report.lock_owner_state in ('alive', 'unknown', 'corrupted')
            or report.task_state in ('executing', 'paused', 'rollback_in_progress', 'updating', 'recheck_required')
        )
        if report.task_state == 'completed' and not has_issue:
            if report.can_rollback:
                self.label_recovery_hint.setText(
                    f'当前目录有已完成待提交的合并结果（{report.task_id}），请在 IDEA 验证后手动提交；如需撤销可点击右侧精准回滚。'
                )
                self.recovery_banner.setVisible(True)
            else:
                self.recovery_banner.setVisible(False)
            return
        if not has_issue:
            self.recovery_banner.setVisible(False)
            return
        msg = f'检测到该目录存在未完成的合并任务（{report.task_id or "异常现场"}，状态：{report.task_state or "待核查"}）'
        if report.diagnostics:
            msg += f'：{report.diagnostics[0]}'
        self.label_recovery_hint.setText(msg)
        self.recovery_banner.setVisible(True)

    def _on_source_url_edited(self, text: str) -> None:
        normalized = normalize_svn_url(text) if text.strip() else ''
        if normalized == self._session.source_url:
            return
        self._log_req_id += 1
        self._diff_req_id += 1
        self._cancel_slot_worker('log')
        self._cancel_slot_worker('diff')
        self.btn_load_logs.setEnabled(True)
        self.btn_load_more.setEnabled(False)
        self._invalidate_preview_only()
        self._diff_cache.clear()
        self._session.reset_task_context(
            target_wc_path=self.input_target_wc.text().strip(),
            target_url=self._detected_target_url,
            source_url=normalized,
        )
        rev_blocker = QSignalBlocker(self.input_revisions)
        self.input_revisions.clear()
        del rev_blocker
        self._invalid_rev_tokens = []
        self._render_log_table()
        self._clear_diff_pane()
        self._refresh_action_bar()

    def _on_revisions_text_edited(self, text: str) -> None:
        revs, invalid = parse_revision_text(text)
        self._invalid_rev_tokens = invalid
        changed = self._session.set_revisions_batch(revs)
        if changed or invalid:
            self._invalidate_preview_only(preserve_exclusions=True)
        self._sync_log_checkboxes_from_session()
        self._refresh_action_bar()

    def _sync_revisions_text_from_session(self) -> None:
        revs = self._session.ordered_selected_revisions()
        self._invalid_rev_tokens = []
        blocker = QSignalBlocker(self.input_revisions)
        self.input_revisions.setText(','.join(str(r) for r in revs))
        del blocker

    def _on_load_logs_clicked(self) -> None:
        raw_url = self.input_source_url.text().strip()
        if not raw_url:
            show_warning(self, '缺少开发分支地址', '请先粘贴开发分支的完整 SVN 地址。')
            return
        clean_url = normalize_svn_url(raw_url)
        try:
            same_source = bool(self._session.source_url) and (
                canonical_svn_url(clean_url) == canonical_svn_url(self._session.source_url)
            )
        except ValueError:
            same_source = clean_url == self._session.source_url
        if not same_source and self._session.source_url:
            self._on_source_url_edited(raw_url)
        else:
            self._session.source_url = clean_url
        self._fetch_logs(clean_url, append=False, start_revision=None)

    def _on_load_more_logs(self) -> None:
        oldest = self._session.oldest_loaded_revision()
        if not self._session.source_url or oldest is None or oldest <= 1:
            self.btn_load_more.setEnabled(False)
            return
        self._fetch_logs(self._session.source_url, append=True, start_revision=oldest - 1)

    def _fetch_logs(
        self,
        source_url: str,
        *,
        append: bool,
        start_revision: int | None,
    ) -> None:
        self._log_req_id += 1
        req_id = self._log_req_id
        launch_wc = self.input_target_wc.text().strip()
        launch_source_url = normalize_svn_url(source_url)
        self.btn_load_logs.setEnabled(False)
        self.btn_load_more.setEnabled(False)
        self.label_log_stats.setText('正在只读加载开发分支提交日志…')
        peg = self._session.source_info.revision if (append and self._session.source_info) else None

        def _work(cancel_token: SvnCancelToken):
            return get_log(
                source_url,
                limit=_DEFAULT_LOG_PAGE_SIZE,
                start_revision=start_revision,
                stop_on_copy=True,
                peg_revision=peg,
                cancel_token=cancel_token,
            )

        def _ok(done_id: int, payload: object) -> None:
            if done_id != self._log_req_id:
                return
            cur_wc = self.input_target_wc.text().strip()
            cur_src = self.input_source_url.text().strip()
            try:
                src_matches = bool(cur_src) and canonical_svn_url(cur_src) == canonical_svn_url(launch_source_url)
            except ValueError:
                src_matches = normalize_svn_url(cur_src) == launch_source_url
            if cur_wc != launch_wc or not src_matches:
                self.btn_load_logs.setEnabled(True)
                self.btn_load_more.setEnabled(self._session.has_more_logs)
                return
            self.btn_load_logs.setEnabled(True)
            source_info, entries = payload  # type: ignore[misc]
            had_preview = (self._session.preflight_report is not None or self._session.stage2_report is not None)
            self._session.set_loaded_logs(
                source_info,
                entries,
                append=append,
                page_limit=_DEFAULT_LOG_PAGE_SIZE,
                preserve_selection=(not append),
            )
            preview_invalidated = (
                not append
                and had_preview
                and self._session.preflight_report is None
            )
            if preview_invalidated:
                self._cancel_inflight_preview('开发分支提交记录已变化，已保留现有排除项，请重新点击「预览合并」核验。')
                self._sync_hunk_checkboxes_from_session()
            self._render_log_table()
            self.detail_tabs.setCurrentIndex(0)
            self._refresh_action_bar()

        def _err(done_id: int, err_msg: str) -> None:
            if done_id != self._log_req_id:
                return
            self.btn_load_logs.setEnabled(True)
            self.btn_load_more.setEnabled(self._session.has_more_logs)
            self.label_log_stats.setText(f'加载日志失败：{err_msg}')
            show_error(self, '读取开发分支日志失败', err_msg)

        self._start_worker('log', req_id, _work, _ok, _err)

    def _on_filter_changed(self) -> None:
        self._session.set_filter(
            keyword=self.input_filter_kw.text(),
            author=self.input_filter_author.text(),
            date_from=self.input_filter_from.text(),
            date_to=self.input_filter_to.text(),
        )
        self._render_log_table()
        self._refresh_action_bar()

    def _on_reset_filter(self) -> None:
        for widget in (self.input_filter_kw, self.input_filter_author, self.input_filter_from, self.input_filter_to):
            blocker = QSignalBlocker(widget)
            widget.clear()
            del blocker
        self._on_filter_changed()

    def _render_log_table(self) -> None:
        self._populating_table = True
        preview_rev = self._preview_revision
        preview_row = -1
        sel_model = self.log_table.selectionModel()
        table_blocker = QSignalBlocker(self.log_table)
        sel_blocker = QSignalBlocker(sel_model) if sel_model is not None else None
        try:
            visible = self._session.filtered_entries()
            selected_set = self._session.selected_revisions
            self.log_table.setRowCount(len(visible))
            for row, entry in enumerate(visible):
                if preview_rev is not None and entry.revision == preview_rev:
                    preview_row = row
                chk = QTableWidgetItem('')
                chk.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsUserCheckable)
                chk.setCheckState(Qt.CheckState.Checked if entry.revision in selected_set else Qt.CheckState.Unchecked)
                chk.setData(Qt.ItemDataRole.UserRole, entry.revision)
                self.log_table.setItem(row, 0, chk)
                self.log_table.setItem(row, 1, QTableWidgetItem(f'r{entry.revision}'))
                self.log_table.setItem(row, 2, QTableWidgetItem(entry.author))
                self.log_table.setItem(row, 3, QTableWidgetItem(_format_svn_date(entry.date)))
                msg_item = QTableWidgetItem(' '.join(entry.message.splitlines()).strip())
                msg_item.setToolTip(entry.message)
                self.log_table.setItem(row, 4, msg_item)
                paths_item = QTableWidgetItem(entry.paths_summary)
                paths_item.setToolTip('\n'.join(f'{p.action} {p.path}' for p in entry.changed_paths[:30]))
                self.log_table.setItem(row, 5, paths_item)
            if preview_row >= 0:
                self.log_table.selectRow(preview_row)
            else:
                self.log_table.clearSelection()
            total = len(self._session.log_entries)
            if total == 0:
                self.label_log_stats.setText('未加载开发分支日志（新任务默认零勾选）')
            else:
                self.label_log_stats.setText(f'显示 {len(visible)} / 已加载 {total} 条（筛选不会改变已选版本号）')
            self.btn_load_more.setEnabled((not self._merge_running) and self._session.has_more_logs)
            self.btn_clear_selection.setEnabled((not self._merge_running) and bool(self._session.selected_revisions))
        finally:
            if sel_blocker is not None:
                del sel_blocker
            del table_blocker
            self._populating_table = False

    def _sync_log_checkboxes_from_session(self) -> None:
        self._populating_table = True
        blocker = QSignalBlocker(self.log_table)
        try:
            selected_set = self._session.selected_revisions
            for row in range(self.log_table.rowCount()):
                chk = self.log_table.item(row, 0)
                if chk is None:
                    continue
                rev = chk.data(Qt.ItemDataRole.UserRole)
                if rev is not None:
                    chk.setCheckState(Qt.CheckState.Checked if int(rev) in selected_set else Qt.CheckState.Unchecked)
            self.btn_clear_selection.setEnabled(bool(selected_set))
        finally:
            del blocker
            self._populating_table = False

    def _on_log_item_changed(self, item: QTableWidgetItem) -> None:
        if self._populating_table or item.column() != 0:
            return
        rev = item.data(Qt.ItemDataRole.UserRole)
        if rev is None:
            return
        checked = (item.checkState() == Qt.CheckState.Checked)
        if self._session.set_revision_selected(int(rev), checked):
            self._sync_revisions_text_from_session()
            self._invalidate_preview_only(preserve_exclusions=True)
            self.btn_clear_selection.setEnabled(bool(self._session.selected_revisions))
            self._refresh_action_bar()

    def _on_clear_selection(self) -> None:
        self._session.clear_selection()
        self._sync_revisions_text_from_session()
        self._invalidate_preview_only()
        self._sync_log_checkboxes_from_session()
        self._refresh_action_bar()

    def _clear_diff_pane(self) -> None:
        self._preview_revision = None
        self._preview_source_url = ''
        self.label_preview_header.setText('点击左侧日志行查看变更文件与原始差异（点击不会改变勾选）')
        self.changed_paths_tree.clear()
        self.diff_viewer.clear()

    def _on_log_row_selected(self) -> None:
        if self._populating_table:
            return
        row = self.log_table.currentRow()
        if row < 0:
            return
        chk = self.log_table.item(row, 0)
        if chk is None:
            return
        rev = chk.data(Qt.ItemDataRole.UserRole)
        if rev is None:
            return
        entry = self._session.entries_by_revision().get(int(rev))
        if entry is not None:
            self._preview_log_entry(entry)

    def _preview_log_entry(self, entry: SvnLogEntry) -> None:
        source_url = self._session.source_url
        self._preview_revision = entry.revision
        self._preview_source_url = source_url
        self.label_preview_header.setText(
            f'r{entry.revision} | {entry.author} | {_format_svn_date(entry.date)}\n'
            f'{entry.message or "（无提交说明）"}'
        )
        self.changed_paths_tree.clear()
        for cp in entry.changed_paths:
            copy_hint = f'复制自 {cp.copyfrom_path}@r{cp.copyfrom_rev}' if cp.copyfrom_path else ''
            self.changed_paths_tree.addTopLevelItem(QTreeWidgetItem([cp.action, cp.path, cp.kind or '—', copy_hint]))
        if not source_url:
            self.diff_viewer.setPlainText('缺少源分支地址，无法加载差异。')
            return
        peg = self._session.source_info.revision if self._session.source_info else None
        cache_key = (source_url, str(peg or ''), entry.revision)
        if cache_key in self._diff_cache:
            text, note = self._diff_cache[cache_key]
            self.diff_viewer.setPlainText((note + '\n' + text) if note else text)
            return
        self._diff_req_id += 1
        req_id = self._diff_req_id
        self.diff_viewer.setPlainText(f'正在读取 r{entry.revision} 原始统一差异…')

        def _work(cancel_token: SvnCancelToken):
            raw = get_revision_diff_bytes(source_url, entry.revision, peg_revision=peg, cancel_token=cancel_token)
            return decode_preview_bytes(raw)

        def _ok(done_id: int, payload: object) -> None:
            if (
                done_id != self._diff_req_id
                or self._preview_revision != entry.revision
                or self._preview_source_url != source_url
            ):
                return
            text, note = payload  # type: ignore[misc]
            self._diff_cache[cache_key] = (text, note)
            self.diff_viewer.setPlainText((note + '\n' + text) if note else text)

        def _err(done_id: int, err_msg: str) -> None:
            if (
                done_id != self._diff_req_id
                or self._preview_revision != entry.revision
                or self._preview_source_url != source_url
            ):
                return
            self.diff_viewer.setPlainText(f'读取 r{entry.revision} 差异失败：\n{err_msg}')

        self._start_worker('diff', req_id, _work, _ok, _err)

    def _on_direction_confirm_toggled(self, checked: bool) -> None:
        if self._populating_preview:
            return
        pf = self._session.preflight_report
        src_u = (pf.source_url if pf is not None else self.input_source_url.text().strip())
        dst_u = (pf.target_url if pf is not None else self._detected_target_url)
        if not src_u or not dst_u:
            return
        if self._session.set_direction_confirmed(src_u, dst_u, checked):
            self._session.set_preflight_report(None, preserve_exclusions=True)
            self._cancel_inflight_preview('已更新合并方向确认，请重新点击「预览合并」完成核验。')
            self._refresh_action_bar()

    def _on_preview_merge_clicked(self) -> None:
        self._start_preview_run(continue_scan=False)

    def _on_continue_scan_clicked(self) -> None:
        self._start_preview_run(continue_scan=True)

    def _start_preview_run(self, *, continue_scan: bool) -> None:
        wc_path = self.input_target_wc.text().strip()
        source_url = self.input_source_url.text().strip()
        revs, invalid = parse_revision_text(self.input_revisions.text())
        self._invalid_rev_tokens = invalid
        if invalid:
            show_warning(
                self,
                '提交版本号格式不正确',
                f'无法识别以下版本号：{", ".join(invalid[:10])}\n请使用逗号分隔具体提交号（如 103,105,108）或从日志勾选。',
            )
            return
        self._session.set_revisions_batch(revs)
        self._sync_log_checkboxes_from_session()

        confirmed_dir = self._session.confirmed_direction_pair
        excluded_hunks = frozenset(self._session.excluded_hunk_ids)
        confirmed_reverts = frozenset(self._session.confirmed_revert_revs)
        confirmed_revert_bindings = dict(self._session.confirmed_revert_bindings)
        confirmed_logic_ids = frozenset(self._session.confirmed_logic_risk_ids)
        confirmed_logic_bindings = dict(self._session.confirmed_logic_risk_bindings)
        confirmed_suspected = frozenset(self._session.confirmed_suspected_ids)
        config_decisions = dict(self._session.config_decisions)
        if not continue_scan:
            self._session.stage2_scan_cache = Stage2ScanCache()
        scan_cache = self._session.stage2_scan_cache
        model_catalog_loader = self._model_catalog_loader
        model_resolver = self._model_resolver

        self._preview_req_id += 1
        req_id = self._preview_req_id
        launch_sig = self._current_preview_input_signature()
        self._preview_running = True
        self._cancel_slot_worker('preview')
        self.btn_preview_merge.setEnabled(False)
        self.btn_continue_scan.setEnabled(False)
        self.label_gate_reason.setText('正在核对目标目录、分支关系、差异块与原有逻辑影响（只读，不修改任何文件）…')

        def _work(cancel_token: SvnCancelToken):
            pf = run_zero_config_preflight(
                target_wc_path=wc_path,
                source_url=source_url,
                selected_revisions=revs,
                confirmed_direction_pair=confirmed_dir,
                check_remote=True,
                stop_on_copy=True,
                cancel_token=cancel_token,
            )
            # 仅作界面提示展示：普通无冲突合并预览不向任何模型发送请求
            _prof, _hosts, _mids, model_note = resolve_auto_merge_model(
                catalog_loader=model_catalog_loader,
                resolver=model_resolver,
            )
            if not pf.passed:
                return pf, None, model_note
            s2 = run_stage2_readonly_analysis(
                preflight_report=pf,
                source_log_entries=None,
                excluded_hunk_ids=excluded_hunks,
                confirmed_revert_revs=confirmed_reverts,
                confirmed_revert_bindings=confirmed_revert_bindings,
                confirmed_logic_risk_ids=confirmed_logic_ids,
                confirmed_logic_risk_bindings=confirmed_logic_bindings,
                confirmed_suspected_ids=confirmed_suspected,
                config_decisions=config_decisions,
                model_profile=None,
                ai_requested=False,
                scan_cache=scan_cache,
                cancel_token=cancel_token,
            )
            return pf, s2, model_note

        def _ok(done_id: int, payload: object) -> None:
            if done_id != self._preview_req_id:
                return
            if self._current_preview_input_signature() != launch_sig:
                self._preview_running = False
                self.btn_preview_merge.setEnabled(True)
                self._cancel_inflight_preview('预览期间选择或取舍已变更，旧结果已作废，请重新点击「预览合并」。')
                self._refresh_action_bar()
                return
            self._preview_running = False
            self.btn_preview_merge.setEnabled(True)
            pf, s2, model_note = payload  # type: ignore[misc]
            self.label_model_status.setText(f'AI 协助策略：普通无冲突合并不调用 AI；{model_note}')
            if pf.target_url:
                self._detected_target_url = pf.target_url
                self._session.target_url = pf.target_url
            if pf.target_wc_snapshot is not None:
                self._detected_target_rev = int(pf.target_wc_snapshot.info.revision)
                self._detected_target_ok = True
                wc = pf.target_wc_snapshot
                remote_txt = '远端有新提交' if wc.remote_behind else ('已同步最新' if wc.remote_check_performed else '远端核查失败')
                clean_txt = '有未提交修改' if wc.has_local_changes else '干净'
                self.label_target_info.setText(f'目标 SVN：{wc.info.url}（本地 r{wc.info.revision}，{clean_txt}，{remote_txt}）')
            self._session.set_preflight_report(pf)
            self._session.set_stage2_report(s2)
            self._render_preview_and_risks(pf, s2)
            if s2 is not None:
                self.detail_tabs.setCurrentIndex(1)
            else:
                self.detail_tabs.setCurrentIndex(2)
            self._refresh_action_bar()

        def _err(done_id: int, err_msg: str) -> None:
            if done_id != self._preview_req_id:
                return
            self._preview_running = False
            self.btn_preview_merge.setEnabled(True)
            self._session.set_preflight_report(None, preserve_exclusions=True)
            self._render_preview_and_risks(None, None)
            self._refresh_action_bar()
            self.label_gate_reason.setText(f'预览合并异常：{err_msg}')
            show_error(self, '预览合并失败', err_msg)

        self._start_worker('preview', req_id, _work, _ok, _err)

    def _render_preview_and_risks(
        self,
        pf: Stage1PreflightReport | None,
        s2: Stage2AnalysisReport | None,
    ) -> None:
        self._populating_preview = True
        self._config_combos.clear()
        self._config_items.clear()
        try:
            self.stage2_hunks_tree.clear()
            self.stage2_hunk_preview.clear()
            self.stage2_history_tree.clear()
            self.stage2_history_preview.clear()
            self.stage2_dep_tree.clear()
            self.stage2_detail_preview.clear()
            self.risk_tree.clear()
            self.preview_summary_view.clear()
            self.btn_continue_scan.setVisible(False)
            self.btn_continue_scan.setEnabled(False)

            if pf is None:
                self.chk_confirm_direction.setVisible(False)
                return

            pal = ThemeManager.instance().palette()
            sev_labels = {'block': '阻塞', 'warning': '风险提示', 'info': '信息'}
            sev_colors = {
                'block': pal.get('DANGER', '#C14653'),
                'warning': pal.get('WARNING', '#C77818'),
                'info': pal.get('TEXT_MUTED', '#615D73'),
            }

            need_dir_confirm = any(i.code == 'DIRECTION_CONFIRMATION_REQUIRED' for i in pf.issues)
            self.chk_confirm_direction.setVisible(need_dir_confirm)
            if need_dir_confirm:
                try:
                    cur_pair = (canonical_svn_url(pf.source_url), canonical_svn_url(pf.target_url))
                except ValueError:
                    cur_pair = (pf.source_url, pf.target_url)
                self.chk_confirm_direction.setChecked(self._session.confirmed_direction_pair == cur_pair)

            src_name = _branch_short_label(pf.source_url, '开发分支')
            dst_name = _branch_short_label(pf.target_url, '目标分支')
            rev_seq = '、'.join(f'r{r}' for r in pf.selected_revisions) if pf.selected_revisions else '未选版本'
            summary_lines = [
                f'预览方向：{src_name} {rev_seq} → 本地 {dst_name}',
                f'源地址：{pf.source_url or "（空）"}',
                f'目标地址：{pf.target_url or "（空）"}  |  本地目录：{pf.target_wc_path}',
            ]

            all_issues = list(s2.blocking_issues) + list(s2.warnings) if s2 is not None else list(pf.issues)
            if s2 is not None:
                # 补入预检中的 info（如用户确认方向）
                for it in pf.issues:
                    if it.severity == 'info':
                        all_issues.append(it)
                skip_cnt = sum(1 for h in s2.history_findings if h.status == 'already_in_target')
                excluded_rev_cnt = sum(
                    1 for sa in s2.split_assessments
                    if not sa.approved_hunk_ids and sa.excluded_hunk_ids
                    and not any(h.revision == sa.revision and h.status == 'already_in_target' for h in s2.history_findings)
                )
                pending_rev_cnt = max(0, len(s2.selected_revisions) - skip_cnt - excluded_rev_cnt)
                confirmed_revert_cnt = sum(
                    1 for h in s2.history_findings
                    if h.status == 'reverted_confirmed' and h.revision in self._session.confirmed_revert_revs
                )
                pending_revert_cnt = sum(
                    1 for h in s2.history_findings
                    if h.status == 'reverted_confirmed' and h.revision not in self._session.confirmed_revert_revs
                )
                part_cnt = sum(1 for h in s2.history_findings if h.status == 'partially_in_target')
                logic_codes = (
                    'LOGIC_GUARD_REMOVED',
                    'LOGIC_CALL_ORDER_CHANGED',
                    'LOGIC_PRESERVATION_REVIEW',
                    'LOGIC_GUARD_WRAPPED',
                    'LOGIC_EARLY_EXIT_BYPASS',
                    'NATIVE_MERGE_CONFLICT_POSSIBLE',
                    'LOGIC_SCOPE_SCAN_INCOMPLETE',
                )
                logic_cnt = sum(
                    1 for it in (*s2.blocking_issues, *s2.warnings)
                    if it.code in logic_codes
                )
                summary_lines.append(
                    f'统计：待处理 {pending_rev_cnt} 版 | 已合入跳过 {skip_cnt} | 已排除 {excluded_rev_cnt} | 部分合入 {part_cnt} | '
                    f'曾回退待确认 {pending_revert_cnt}（已确认 {confirmed_revert_cnt}） | '
                    f'配置项 {len(s2.config_items)} | 原有逻辑核查 {logic_cnt}'
                )
                verdict, reason = s2.evaluate_verdict(
                    self._session.confirmed_suspected_ids,
                    self._session.confirmed_logic_risk_ids,
                )
                summary_lines.append(f'预览结论：{reason}')
                if s2.coverage.can_continue_scan:
                    self.btn_continue_scan.setVisible(True)
                    self.btn_continue_scan.setEnabled(True)
                self._populate_hunks_tree(s2)
                self._populate_history_tree(s2)
                self._populate_dep_and_config_tree(s2)
            else:
                summary_lines.append(
                    '预览结论：预检存在阻塞项，请查看「风险与校验」页签处理后再试。'
                )

            self.preview_summary_view.setPlainText('\n'.join(summary_lines))

            for issue in all_issues:
                sev_label = sev_labels.get(issue.severity, issue.severity)
                is_confirmable_logic = (
                    issue.confirmable
                    and issue.code in CONFIRMABLE_LOGIC_RISK_CODES
                    and bool(issue.confirmation_id)
                )
                if is_confirmable_logic:
                    sev_label = '待确认' if issue.confirmation_id not in self._session.confirmed_logic_risk_ids else '已确认'
                elif issue.code in NON_CONFIRMABLE_LOGIC_RISK_CODES:
                    sev_label = '硬阻断'
                node = QTreeWidgetItem([
                    sev_label,
                    issue.code,
                    issue.message,
                    issue.detail,
                ])
                if is_confirmable_logic:
                    node.setFlags(node.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                    node.setCheckState(
                        0,
                        Qt.CheckState.Checked
                        if issue.confirmation_id in self._session.confirmed_logic_risk_ids
                        else Qt.CheckState.Unchecked,
                    )
                    color_key = 'SUCCESS' if issue.confirmation_id in self._session.confirmed_logic_risk_ids else 'WARNING'
                    node.setForeground(0, QColor(pal.get(color_key, '#C77818')))
                    node.setData(0, Qt.ItemDataRole.UserRole, ('logic_risk', issue.confirmation_id))
                else:
                    node.setFlags(node.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
                    node.setForeground(0, QColor(sev_colors.get(issue.severity, '#262438')))
                self.risk_tree.addTopLevelItem(node)
        finally:
            self._populating_preview = False

    def _populate_hunks_tree(self, s2: Stage2AnalysisReport) -> None:
        status_labels = {
            'exact_match_ready': '可精确应用',
            'already_present': '已存在（跳过）',
            'ambiguous_duplicate_context': '重复上下文（暂停）',
            'context_mismatch': '上下文不符（暂停）',
            'target_file_missing': '目标缺文件（暂停）',
            'overlapping_hunks': '行区间重叠（暂停）',
            'file_too_large': '文件过大（暂停）',
            'binary_or_unreadable': '二进制/不可读',
        }
        excluded = self._session.excluded_hunk_ids
        for sa in s2.split_assessments:
            match_map = {m.hunk_id: m for m in sa.hunk_matches}
            for fp in sa.files:
                for hunk in fp.hunks:
                    m = match_map.get(hunk.hunk_id)
                    st_text = status_labels.get(m.status, m.status) if m else '待核实'
                    desc = m.reason if m else ''
                    node = QTreeWidgetItem(['', hunk.hunk_id, st_text, desc])
                    node.setFlags(node.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                    node.setCheckState(0, Qt.CheckState.Unchecked if hunk.hunk_id in excluded else Qt.CheckState.Checked)
                    if hunk.is_config_file:
                        preview = redact_config_diff_lines(hunk.raw_lines, relative_path=hunk.relative_path).text
                    else:
                        preview = redact_model_text('\n'.join(hunk.raw_lines)).text
                    node.setData(0, Qt.ItemDataRole.UserRole, (hunk.hunk_id, preview))
                    self.stage2_hunks_tree.addTopLevelItem(node)

    def _populate_history_tree(self, s2: Stage2AnalysisReport) -> None:
        st_labels = {
            'pending': '待合入',
            'already_in_target': '已合入（自动跳过）',
            'partially_in_target': '部分已合入',
            'reverted_confirmed': '确认曾回退（需确认）',
            'not_merged_conflict_possible': '待合入（可能冲突，需确认）',
            'needs_verification': '待核实（暂停）',
            'history_incomplete': '历史未扫完（暂停）',
        }
        confirmed_revs = self._session.confirmed_revert_revs
        for hf in s2.history_findings:
            clue = ''
            if hf.first_merge_rev and hf.revert_rev:
                clue = f'首合 r{hf.first_merge_rev} → 回退 r{hf.revert_rev}'
            elif hf.first_merge_rev:
                clue = f'首合 r{hf.first_merge_rev}'
            node = QTreeWidgetItem(['', f'r{hf.revision}', st_labels.get(hf.status, hf.status), clue, hf.summary])
            if hf.status == 'reverted_confirmed':
                node.setFlags(node.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                node.setCheckState(0, Qt.CheckState.Checked if hf.revision in confirmed_revs else Qt.CheckState.Unchecked)
            else:
                node.setFlags(node.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
            detail_lines = [hf.summary]
            if hf.present_hunk_ids:
                detail_lines.append(f'已存在（跳过）：{", ".join(hf.present_hunk_ids)}')
            if hf.reverted_hunk_ids:
                detail_lines.append(f'曾回退（确认后恢复）：{", ".join(hf.reverted_hunk_ids)}')
            if hf.missing_hunk_ids:
                detail_lines.append(f'缺失待处理：{", ".join(hf.missing_hunk_ids)}')
            if hf.unverifiable_items:
                detail_lines.append('未核实项：\n- ' + '\n- '.join(hf.unverifiable_items))
            if hf.evidence:
                detail_lines.append('依据：\n- ' + '\n- '.join(hf.evidence))
            node.setData(0, Qt.ItemDataRole.UserRole, (hf.revision, hf.status, '\n'.join(detail_lines)))
            self.stage2_history_tree.addTopLevelItem(node)

    def _populate_dep_and_config_tree(self, s2: Stage2AnalysisReport) -> None:
        pal = ThemeManager.instance().palette()
        grade_meta = {
            'definite_missing': ('明确缺失', pal.get('DANGER', '#C14653')),
            'suspected': ('疑似依赖', pal.get('WARNING', '#C77818')),
            'coverage_gap': ('覆盖缺口', pal.get('TEXT_MUTED', '#615D73')),
        }
        for df in s2.dependency_findings:
            label, color_hex = grade_meta.get(df.grade, (df.grade, '#262438'))
            node = QTreeWidgetItem(['', label, df.symbol, df.relative_path, df.message])
            node.setForeground(1, QColor(color_hex))
            if df.grade == 'suspected':
                node.setFlags(node.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                node.setCheckState(
                    0,
                    Qt.CheckState.Checked if df.finding_id in self._session.confirmed_suspected_ids else Qt.CheckState.Unchecked,
                )
            else:
                node.setFlags(node.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
            node.setData(0, Qt.ItemDataRole.UserRole, ('dep', df.finding_id, df.grade, df.message))
            self.stage2_dep_tree.addTopLevelItem(node)

        for cfg in s2.config_items:
            node = QTreeWidgetItem(['', '配置取舍', cfg.relative_path, f'r{cfg.revision}', cfg.summary])
            node.setForeground(1, QColor(pal.get('WARNING', '#C77818')))
            node.setData(0, Qt.ItemDataRole.UserRole, ('cfg', cfg.item_id, cfg.redacted_diff_preview))
            self.stage2_dep_tree.addTopLevelItem(node)
            combo = QComboBox(self.stage2_dep_tree)
            combo.addItem('请选择处理方式…', '')
            combo.addItem('保留目标配置（推荐）', 'keep_target')
            if cfg.add_only_hunk_ids():
                combo.addItem('仅合入纯新增配置项…', 'merge_selected_hunks')
            combo.addItem('确认整体合入', 'merge_all')
            combo.addItem('暂缓处理', 'defer')
            cur_dec = self._session.config_decisions.get(cfg.item_id)
            if cur_dec is not None:
                idx = combo.findData(cur_dec.action)
                if idx >= 0:
                    combo.setCurrentIndex(idx)
            combo.currentIndexChanged.connect(lambda _i, cid=cfg.item_id: self._on_config_action_changed(cid))
            self.stage2_dep_tree.setItemWidget(node, 0, combo)
            self._config_combos[cfg.item_id] = combo
            self._config_items[cfg.item_id] = cfg

    def _on_hunk_item_changed(self, item: QTreeWidgetItem, col: int) -> None:
        if self._populating_preview or col != 0:
            return
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if not data:
            return
        hid = str(data[0])
        if self._session.set_hunk_excluded(hid, item.checkState(0) != Qt.CheckState.Checked):
            self._cancel_inflight_preview('已调整差异块选择，旧预览结果已作废，请点击「预览合并」重新核验。')
            self._refresh_action_bar()

    def _on_hunk_selected(self) -> None:
        item = self.stage2_hunks_tree.currentItem()
        if item is None:
            return
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if data:
            self.stage2_hunk_preview.setPlainText(str(data[1] or ''))

    def _on_history_item_changed(self, item: QTreeWidgetItem, col: int) -> None:
        if self._populating_preview or col != 0:
            return
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if not data or data[1] != 'reverted_confirmed':
            return
        if self._session.set_revert_confirmed(int(data[0]), item.checkState(0) == Qt.CheckState.Checked):
            self._cancel_inflight_preview('已更新回退恢复确认，旧预览结果已作废，请点击「预览合并」重新核验。')
            self._refresh_action_bar()

    def _on_history_selected(self) -> None:
        item = self.stage2_history_tree.currentItem()
        if item is None:
            return
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if data:
            self.stage2_history_preview.setPlainText(str(data[2] or ''))

    def _on_dep_item_changed(self, item: QTreeWidgetItem, col: int) -> None:
        if self._populating_preview or col != 0:
            return
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if not data or data[0] != 'dep' or data[2] != 'suspected':
            return
        if self._session.set_suspected_confirmed(str(data[1]), item.checkState(0) == Qt.CheckState.Checked):
            self._cancel_inflight_preview('已调整疑似依赖确认，旧预览结果已作废，请点击「预览合并」重新核验。')
            self._refresh_action_bar()

    def _on_dep_selected(self) -> None:
        item = self.stage2_dep_tree.currentItem()
        if item is None:
            return
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if not data:
            return
        if data[0] == 'cfg':
            self.stage2_detail_preview.setPlainText(str(data[2] or '（无配置差异预览）'))
        else:
            self.stage2_detail_preview.setPlainText(str(data[3] or ''))

    def _on_config_action_changed(self, item_id: str) -> None:
        if self._populating_preview:
            return
        cfg = self._config_items.get(item_id)
        combo = self._config_combos.get(item_id)
        if cfg is None or combo is None:
            return
        action = str(combo.currentData() or '').strip()
        changed = False
        if action == 'merge_selected_hunks':
            prev = self._session.config_decisions.get(item_id)
            dlg = _ConfigHunkSelectDialog(cfg, preselected=(prev.approved_hunk_ids if prev else ()), parent=self)
            if dlg.exec() != QDialog.DialogCode.Accepted:
                self._populating_preview = True
                try:
                    prev_idx = combo.findData(prev.action if prev else '')
                    combo.setCurrentIndex(prev_idx if prev_idx >= 0 else 0)
                finally:
                    self._populating_preview = False
                return
            changed = self._session.set_config_decision(cfg, action, approved_hunk_ids=dlg.selected_hunk_ids())
        else:
            changed = self._session.set_config_decision(cfg, action)
        if changed:
            self._sync_hunk_checkboxes_from_session()
            self._cancel_inflight_preview('已调整配置取舍，旧预览结果已作废，请点击「预览合并」重新核验。')
            self._refresh_action_bar()

    def _refresh_action_bar(self) -> None:
        revs = self._session.ordered_selected_revisions()
        src_label = _branch_short_label(self.input_source_url.text(), '开发分支')
        dst_label = _branch_short_label(self._detected_target_url, '目标分支')
        if self._detected_target_url and self.input_source_url.text().strip() and revs:
            rev_str = '、'.join(f'r{r}' for r in revs)
            self.label_direction_summary.setText(f'{src_label} {rev_str} → 本地 {dst_label}')
        elif revs:
            hidden = self._session.hidden_selected_revisions()
            hidden_note = f'（其中 {len(hidden)} 个被当前筛选隐藏）' if hidden else ''
            self.label_direction_summary.setText(f'已选 {len(revs)} 个提交：{"、".join(f"r{r}" for r in revs)}{hidden_note}')
        else:
            self.label_direction_summary.setText('请填写本地目标目录、开发分支地址与提交版本号（初始不选任何版本）')

        pal = ThemeManager.instance().palette()
        if self._merge_running:
            self.label_gate_reason.setText('正在后台执行受控合并批次（遇到冲突将立即暂停，切页不会中止写入）…')
            self.label_gate_reason.setStyleSheet(f'color: {pal.get("TEXT_MUTED", "#615D73")}; font-weight: 500;')
            self.btn_preview_merge.setEnabled(False)
            self.btn_start_merge.setEnabled(False)
            self.btn_continue_scan.setEnabled(False)
            return
        if self._invalid_rev_tokens:
            self.label_gate_reason.setText(
                f'无法识别版本号：{", ".join(self._invalid_rev_tokens[:6])}（请用逗号分隔具体提交号，如 103,105,108）'
            )
            self.label_gate_reason.setStyleSheet(f'color: {pal.get("DANGER", "#C14653")}; font-weight: 500;')
            self.btn_preview_merge.setEnabled(False)
            self.btn_start_merge.setEnabled(False)
            return

        self.btn_preview_merge.setEnabled(not self._preview_running)
        pf = self._session.preflight_report
        s2 = self._session.stage2_report
        stage3b_open = is_stage3b_execution_enabled()
        can_start = False
        if pf is None:
            if not self.input_target_wc.text().strip() or not self.input_source_url.text().strip() or not revs:
                self.label_gate_reason.setText('填完以上三项后点击「预览合并」，系统将自动完成检查。')
                self.label_gate_reason.setStyleSheet(f'color: {pal.get("TEXT_MUTED", "#615D73")};')
            else:
                self.label_gate_reason.setText('就绪：点击「预览合并」执行只读检查（不修改任何文件）。')
                self.label_gate_reason.setStyleSheet(f'color: {pal.get("TEXT_MUTED", "#615D73")};')
        elif not pf.passed:
            first_msg = pf.blocking_issues[0].message if pf.blocking_issues else '存在阻塞项，请查看「风险与校验」。'
            self.label_gate_reason.setText(first_msg)
            self.label_gate_reason.setStyleSheet(f'color: {pal.get("DANGER", "#C14653")}; font-weight: 500;')
        elif s2 is not None:
            verdict, reason = s2.evaluate_verdict(
                self._session.confirmed_suspected_ids,
                self._session.confirmed_logic_risk_ids,
            )
            if verdict == 'passed':
                color = pal.get('SUCCESS', '#19875A')
                if stage3b_open:
                    self.label_gate_reason.setText('预览通过：可点击「开始合并」（仅写入本地未提交工作副本）。')
                    can_start = not self._preview_running
                else:
                    self.label_gate_reason.setText('预览通过（Stage 3B 实际合并写入仍保持禁用，待独立安全复核后开放）。')
            elif verdict in ('awaiting_confirmation', 'incomplete'):
                color = pal.get('WARNING', '#C77818')
                self.label_gate_reason.setText(reason)
            else:
                color = pal.get('DANGER', '#C14653')
                self.label_gate_reason.setText(reason)
            self.label_gate_reason.setStyleSheet(f'color: {color}; font-weight: 500;')
        else:
            self.label_gate_reason.setText('选择或人工取舍已变更，请点击「预览合并」重新核验。')
            self.label_gate_reason.setStyleSheet(f'color: {pal.get("WARNING", "#C77818")}; font-weight: 500;')

        # 统一受 STAGE3B_EXECUTION_ENABLED 门控（默认 False 强制禁用）
        self.btn_start_merge.setEnabled(stage3b_open and can_start)

    def _on_open_recovery_rollback(self) -> None:
        wc_path = self.input_target_wc.text().strip()
        if not wc_path:
            return
        dlg = TaskRecoveryRollbackDialog(
            wc_path,
            tasks_dir=self._tasks_dir,
            process_liveness_checker=self._liveness_checker,
            parent=self,
        )
        dlg.exec()
        if not self._merge_running:
            self._session.set_preflight_report(None, preserve_exclusions=True)
            if wc_path and os.path.isdir(wc_path):
                try:
                    self._update_recovery_banner(
                        inspect_task_recovery(
                            wc_path,
                            tasks_dir=self._tasks_dir,
                            process_liveness_checker=self._liveness_checker,
                        )
                    )
                except Exception:
                    pass
        self._refresh_action_bar()

    def set_language(self, language: str) -> None:
        self.language = language

    def apply_theme(self) -> None:
        self._refresh_action_bar()

    def on_panel_deactivated(self) -> None:
        self._target_req_id += 1
        self._log_req_id += 1
        self._diff_req_id += 1
        self._preview_req_id += 1
        self._preview_running = False
        # S3B-R2-2：切页仅取消只读槽位，绝不强杀正在写入工作副本的 'merge' 写线程
        for slot in ('target', 'log', 'diff', 'preview'):
            self._cancel_slot_worker(slot)
        if not self._merge_running:
            self.btn_load_logs.setEnabled(True)
            self.btn_load_more.setEnabled(self._session.has_more_logs)
            self.btn_preview_merge.setEnabled(not self._invalid_rev_tokens)

    def agent_shutdown_cleanup(self) -> None:
        self._target_req_id += 1
        self._log_req_id += 1
        self._diff_req_id += 1
        self._preview_req_id += 1
        self._merge_req_id += 1
        self._preview_running = False
        self._merge_running = False
        for slot in list(self._slot_workers.keys()):
            self._cancel_slot_worker(slot)
        for worker in list(self._active_workers):
            if _is_alive(worker):
                worker.cancel()
                if worker.isRunning():
                    worker.wait(3000)

    def closeEvent(self, event) -> None:
        self.agent_shutdown_cleanup()
        super().closeEvent(event)

    def _current_preview_input_signature(self) -> tuple:
        raw_src = self.input_source_url.text().strip()
        try:
            canon_src = canonical_svn_url(raw_src) if raw_src else ''
        except ValueError:
            canon_src = normalize_svn_url(raw_src) if raw_src else ''
        return (
            self.input_target_wc.text().strip(),
            canon_src,
            self._session.ordered_selected_revisions(),
            self._session.confirmed_direction_pair,
            frozenset(self._session.excluded_hunk_ids),
            frozenset(self._session.confirmed_revert_revs),
            tuple(sorted((int(k), v) for k, v in self._session.confirmed_revert_bindings.items())),
            frozenset(self._session.confirmed_logic_risk_ids),
            tuple(sorted(self._session.confirmed_logic_risk_bindings.items())),
            frozenset(self._session.confirmed_suspected_ids),
            tuple(sorted(self._session.config_decisions.items())),
        )

    def _cancel_inflight_preview(self, stale_reason: str = '') -> None:
        self._preview_req_id += 1
        self._preview_running = False
        self._cancel_slot_worker('preview')
        if stale_reason:
            self._session.stage2_report = None
        self.btn_preview_merge.setEnabled(not self._invalid_rev_tokens)
        self.btn_continue_scan.setVisible(False)
        self.btn_continue_scan.setEnabled(False)
        if stale_reason:
            lines = self.preview_summary_view.toPlainText().splitlines()
            new_line = f'预览结论：{stale_reason}'
            if lines and lines[-1].startswith('预览结论：'):
                lines[-1] = new_line
            elif lines:
                lines.append(new_line)
            else:
                lines = [new_line]
            self.preview_summary_view.setPlainText('\n'.join(lines))

    def _sync_hunk_checkboxes_from_session(self) -> None:
        self._populating_preview = True
        try:
            excluded = self._session.excluded_hunk_ids
            for idx in range(self.stage2_hunks_tree.topLevelItemCount()):
                node = self.stage2_hunks_tree.topLevelItem(idx)
                if node is None:
                    continue
                data = node.data(0, Qt.ItemDataRole.UserRole)
                if not data:
                    continue
                hid = str(data[0])
                node.setCheckState(0, Qt.CheckState.Unchecked if hid in excluded else Qt.CheckState.Checked)
        finally:
            self._populating_preview = False

    def _on_risk_item_changed(self, item: QTreeWidgetItem, col: int) -> None:
        if self._populating_preview or col != 0:
            return
        data = item.data(0, Qt.ItemDataRole.UserRole)
        if not data or data[0] != 'logic_risk':
            return
        cid = str(data[1])
        checked = item.checkState(0) == Qt.CheckState.Checked
        if self._session.set_logic_risk_confirmed(cid, checked):
            self._cancel_inflight_preview('已调整原有业务逻辑风险确认，旧预览结果已作废，请点击「预览合并」重新复核。')
            self._refresh_action_bar()

    def _on_start_merge_clicked(self) -> None:
        if self._merge_running:
            return
        if not is_stage3b_execution_enabled():
            show_warning(self, '功能尚未开放', 'Stage 3B 实际合并写入门禁当前处于关闭状态（STAGE3B_EXECUTION_ENABLED = False）。')
            return
        pf = self._session.preflight_report
        s2 = self._session.stage2_report
        if pf is None or not pf.passed or s2 is None:
            show_warning(self, '无法开始合并', '请先完成「预览合并」并确保全部核查与确认均已通过。')
            return
        verdict, reason = s2.evaluate_verdict(
            self._session.confirmed_suspected_ids,
            self._session.confirmed_logic_risk_ids,
        )
        if verdict != 'passed':
            show_warning(self, '尚未满足执行条件', reason)
            return
        wc_path = self.input_target_wc.text().strip()
        try:
            journal = create_task_journal_from_stage2(
                preflight_report=pf,
                stage2_report=s2,
                tasks_dir=self._tasks_dir,
            )
        except Exception as exc:
            show_error(self, '建立预写日志失败', redact_sensitive_text(str(exc)))
            return
        self._run_merge_batches_async(journal, split_assessments=s2.split_assessments, wc_path=wc_path)

    def _run_merge_batches_async(self, journal, *, split_assessments, wc_path: str) -> None:
        # S3B-R3-3：启动后台写任务前先取消在途只读槽位并递增对应 req_id，避免并发读锁与过期回调
        self._target_req_id += 1
        self._log_req_id += 1
        self._diff_req_id += 1
        self._preview_req_id += 1
        self._preview_running = False
        for slot in ('target', 'log', 'diff', 'preview'):
            self._cancel_slot_worker(slot)
        self._merge_running = True
        self._set_merge_busy_state(True)
        self._refresh_action_bar()
        self._merge_req_id += 1
        req_id = self._merge_req_id

        def _work(cancel_token: SvnCancelToken):
            return run_merge_task_batches(
                journal,
                split_assessments=split_assessments,
                tasks_dir=self._tasks_dir,
                cancel_token=cancel_token,
            )

        def _finish_merge_run() -> None:
            self._merge_running = False
            self._set_merge_busy_state(False)
            self._session.set_preflight_report(None, preserve_exclusions=True)
            if wc_path and os.path.isdir(wc_path):
                try:
                    self._update_recovery_banner(
                        inspect_task_recovery(
                            wc_path,
                            tasks_dir=self._tasks_dir,
                            process_liveness_checker=self._liveness_checker,
                        )
                    )
                except Exception:
                    pass
            self._refresh_action_bar()

        def _ok(done_id: int, payload: object) -> None:
            if done_id != self._merge_req_id:
                return
            outcome = payload
            cur_journal = getattr(outcome, 'journal', None) or journal
            status = getattr(outcome, 'status', '')
            if status == 'completed':
                _finish_merge_run()
                show_warning(self, '合并已完成（未提交）', getattr(outcome, 'message', ''))
                return
            if status == 'paused_conflict':
                dlg = ConflictResolutionDialog(
                    journal=cur_journal,
                    batch_id=getattr(outcome, 'current_batch_id', ''),
                    conflicts=getattr(outcome, 'conflicts', ()),
                    tasks_dir=self._tasks_dir,
                    model_catalog_loader=self._model_catalog_loader,
                    model_resolver=self._model_resolver,
                    process_liveness_checker=self._liveness_checker,
                    parent=self,
                )
                dlg.exec()
                if dlg.result_action == 'resumed' and dlg.updated_journal is not None:
                    self._run_merge_batches_async(
                        dlg.updated_journal,
                        split_assessments=split_assessments,
                        wc_path=wc_path,
                    )
                    return
                _finish_merge_run()
                if dlg.result_action == 'rollback':
                    self._on_open_recovery_rollback()
                return
            _finish_merge_run()
            show_warning(self, '合并已暂停', getattr(outcome, 'message', '合并已暂停，请核实现场。'))

        def _err(done_id: int, err_msg: str) -> None:
            if done_id != self._merge_req_id:
                return
            _finish_merge_run()
            show_error(self, '执行合并异常', redact_sensitive_text(err_msg))

        self._start_worker('merge', req_id, _work, _ok, _err)

    def _set_merge_busy_state(self, busy: bool) -> None:
        enabled = not busy
        for widget in (
            self.input_target_wc,
            self.btn_browse_target_wc,
            self.input_source_url,
            self.input_revisions,
            self.btn_load_logs,
            self.btn_recovery_rollback,
            self.chk_confirm_direction,
            self.log_table,
            self.stage2_hunks_tree,
            self.stage2_history_tree,
            self.stage2_dep_tree,
            self.risk_tree,
        ):
            widget.setEnabled(enabled)
        self.btn_load_more.setEnabled(enabled and self._session.has_more_logs)
        self.btn_clear_selection.setEnabled(enabled and bool(self._session.selected_revisions))
        if busy:
            self.btn_continue_scan.setEnabled(False)


class TaskRecoveryRollbackDialog(QDialog):
    """后台中断恢复核查与三类精准回滚对话框（仅在检测到未完成任务时按需打开）。"""

    def __init__(
        self,
        wc_path: str,
        *,
        tasks_dir: str | None = None,
        process_liveness_checker=None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle('任务恢复核查与精准回滚')
        self.resize(940, 640)
        self._wc_path = wc_path
        self._tasks_dir = tasks_dir
        self._liveness_checker = process_liveness_checker
        self._report: TaskRecoveryReport | None = None

        self._build_ui()
        self.refresh_inspection()
        clamp_dialog_geometry(self, 940, 640)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)

        self.summary_view = QPlainTextEdit(self)
        self.summary_view.setReadOnly(True)
        self.summary_view.setMaximumHeight(145)
        self.summary_view.setFont(mono_font())
        root.addWidget(self.summary_view)

        tip = QLabel(
            '仅对「可精准撤销」项执行单路径非递归 `svn revert --depth empty`；'
            '「保留现场交人工」与「禁止自动撤销」项严禁覆盖，预览后磁盘变动将立即中止。',
            self,
        )
        tip.setWordWrap(True)
        root.addWidget(tip)

        self.preview_tree = QTreeWidget(self)
        self.preview_tree.setHeaderLabels(['分类', '路径', 'SVN 状态', '计划动作 / 说明', '人工建议'])
        self.preview_tree.setRootIsDecorated(False)
        self.preview_tree.setAlternatingRowColors(True)
        hdr = self.preview_tree.header()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.Interactive)
        self.preview_tree.setColumnWidth(1, 220)
        self.preview_tree.setColumnWidth(4, 210)
        root.addWidget(self.preview_tree, 1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.btn_refresh = QPushButton('重新核查现场', self)
        apply_button(self.btn_refresh, 'secondary')
        self.btn_refresh.clicked.connect(self.refresh_inspection)
        btn_row.addWidget(self.btn_refresh)
        btn_row.addStretch(1)

        self.btn_resume = QPushButton('继续合并（Stage 3B）', self)
        apply_button(self.btn_resume, 'secondary')
        self.btn_resume.setEnabled(False)
        self.btn_resume.clicked.connect(self._on_resume_task)
        btn_row.addWidget(self.btn_resume)

        self.btn_rollback = QPushButton('确认执行精准回滚', self)
        apply_button(self.btn_rollback, 'danger')
        self.btn_rollback.setEnabled(False)
        self.btn_rollback.clicked.connect(self._on_execute_rollback)
        btn_row.addWidget(self.btn_rollback)

        self.btn_takeover = QPushButton('人工接管', self)
        apply_button(self.btn_takeover, 'secondary')
        self.btn_takeover.setEnabled(False)
        self.btn_takeover.clicked.connect(self._on_manual_takeover)
        btn_row.addWidget(self.btn_takeover)

        self.btn_close = QPushButton('关闭', self)
        apply_button(self.btn_close, 'ghost')
        self.btn_close.clicked.connect(self.accept)
        btn_row.addWidget(self.btn_close)
        root.addLayout(btn_row)

    def refresh_inspection(self) -> TaskRecoveryReport:
        report = inspect_task_recovery(
            self._wc_path,
            tasks_dir=self._tasks_dir,
            process_liveness_checker=self._liveness_checker,
        )
        self._report = report
        self._render_report(report)
        return report

    def _render_report(self, report: TaskRecoveryReport) -> None:
        self.preview_tree.clear()
        lines = [
            f'目标工作副本：{report.wc_path}',
            f'锁状态：{report.lock_status_message}',
        ]
        if not report.has_task:
            lines.append('任务状态：当前目标目录暂无已登记的合并任务预写日志（只读核查完成）。')
        elif report.index_corrupted:
            lines.append('任务状态：活动任务索引损坏（已保留原索引文件，禁止继续合并与自动回滚）。')
        else:
            lines.append(
                f'任务 ID：{report.task_id}  |  当前状态：{report.task_state or ("日志损坏" if report.journal_corrupted else "未知")}'
            )
            lines.append(
                f'已完成修订：{", ".join(f"r{r}" for r in report.completed_revisions) or "无"}  |  '
                f'未决/中断修订：{", ".join(f"r{r}" for r in report.in_flight_revisions) or "无"}  |  '
                f'剩余修订：{", ".join(f"r{r}" for r in report.remaining_revisions) or "无"}'
            )
            if report.rollback_preview is not None:
                pv = report.rollback_preview
                lines.append(
                    f'回滚预览基准：r{pv.baseline_wc_revision}  |  预览指纹：{pv.preview_fingerprint[:16]}…  |  '
                    f'可撤销 {len(pv.revertible_items)} / 保留人工 {len(pv.manual_keep_items)} / 禁止撤销 {len(pv.forbidden_items)}'
                )
        for diag in report.diagnostics:
            lines.append(f'诊断：{diag}')
        self.summary_view.setPlainText('\n'.join(lines))

        pal = ThemeManager.instance().palette()
        cat_meta = {
            'revertible': ('可精准撤销', pal.get('SUCCESS', '#19875A')),
            'manual_keep': ('保留现场交人工', pal.get('WARNING', '#C77818')),
            'forbidden': ('禁止自动撤销', pal.get('DANGER', '#C14653')),
        }
        if report.rollback_preview is not None:
            for item in report.rollback_preview.all_items:
                label, color_hex = cat_meta.get(item.category, (item.category, '#262438'))
                node = QTreeWidgetItem([
                    label,
                    item.relative_path or '<工作副本根目录>',
                    f'{item.wc_item} / props:{item.wc_props}',
                    f'[{item.action_plan}] {item.reason}',
                    item.manual_guidance or '—',
                ])
                node.setFlags(node.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
                node.setForeground(0, QColor(color_hex))
                self.preview_tree.addTopLevelItem(node)

        self.btn_resume.setEnabled(report.can_resume)
        self.btn_resume.setToolTip(report.resume_disabled_reason or '从已确认的进度继续执行剩余修订')
        self.btn_rollback.setEnabled(report.can_rollback)
        self.btn_rollback.setToolTip(report.rollback_disabled_reason or '仅撤销「可精准撤销」项并逐项复验基线')
        self.btn_takeover.setEnabled(report.can_manual_takeover)
        self.btn_takeover.setToolTip(report.manual_takeover_disabled_reason or '停止后续调度与延迟回滚，交付人工现场清单')

    def _on_execute_rollback(self) -> None:
        report = self._report
        if report is None or not report.can_rollback or report.rollback_preview is None:
            return
        pv = report.rollback_preview
        msg = (
            f'即将对任务 {report.task_id} 执行单路径非递归精准回滚：\n'
            f'- 目标目录：{pv.wc_path}\n'
            f'- 可精准撤销：{len(pv.revertible_items)} 项\n'
            f'- 保留现场交人工（绝不覆盖）：{len(pv.manual_keep_items)} 项\n'
            f'- 禁止自动撤销（绝不触碰）：{len(pv.forbidden_items)} 项\n\n'
            '首次写入前若磁盘发生任何变化将立即中止（0 项还原）；执行途中若发现外部修改将立即停机保留剩余项。确认继续？'
        )
        if not confirm_action(self, '确认执行精准回滚', msg, confirm_text='确认精准回滚', danger=True):
            return
        res = execute_precise_rollback(
            task_id=report.task_id,
            expected_preview_fingerprint=pv.preview_fingerprint,
            user_confirmed=True,
            expected_wc_path=self._wc_path,
            tasks_dir=self._tasks_dir,
            process_liveness_checker=self._liveness_checker,
        )
        self.refresh_inspection()
        if res.status in ('aborted_drift', 'blocked', 'failed'):
            show_warning(self, '精准回滚未完全执行', res.summary)
        else:
            extra = ''
            if res.unrestored_items:
                extra = '\n未完全恢复项：\n- ' + '\n- '.join(res.unrestored_items)
            show_warning(self, '精准回滚执行结果', res.summary + extra)

    def _on_manual_takeover(self) -> None:
        report = self._report
        if report is None or not report.can_manual_takeover:
            return
        label = report.task_id or '<损坏日志现场>'
        if not confirm_action(
            self,
            '确认人工接管现场',
            f'任务 {label} 将正式转交人工接管并停止一切后续自动写入或延迟回滚，确认继续？',
            confirm_text='确认人工接管',
            danger=True,
        ):
            return
        res = activate_manual_takeover(
            task_id=report.task_id,
            wc_path=self._wc_path,
            expected_journal_revision=(report.journal.journal_revision if report.journal is not None else None),
            tasks_dir=self._tasks_dir,
            process_liveness_checker=self._liveness_checker,
        )
        self.refresh_inspection()
        if not res.succeeded:
            show_warning(self, '人工接管被阻止', res.message)
        else:
            extra = ''
            if res.dirty_paths:
                extra = '\n当前工作副本脏路径：\n- ' + '\n- '.join(res.dirty_paths[:10])
            show_warning(self, '已转交人工接管', res.message + extra)

    def _on_resume_task(self) -> None:
        report = self._report
        if report is None or not report.can_resume or report.journal is None:
            return
        if not is_stage3b_execution_enabled():
            show_warning(self, '功能尚未开放', 'Stage 3B 实际合并写入门禁当前处于关闭状态（STAGE3B_EXECUTION_ENABLED = False）。')
            return
        journal = report.journal
        parent_panel = self.parent()
        model_loader = getattr(parent_panel, '_model_catalog_loader', None)
        model_resolver = getattr(parent_panel, '_model_resolver', None)

        paused = [b for b in journal.batches if b.status == 'paused_conflict']
        while True:
            if paused:
                pb = paused[0]
                try:
                    live_conflicts = list(list_unresolved_conflicts_for_batch(journal.target_wc_path))
                except Exception as exc:
                    show_warning(self, '读取冲突现场失败', redact_sensitive_text(str(exc)))
                    return
                by_rel = {c.relative_path: c for c in live_conflicts}
                persisted_ai = set(pb.ai_resolved_paths)
                for p, snap in sorted(pb.post_batch_snapshots.items()):
                    if p in by_rel:
                        continue
                    was_conflicted = (
                        snap.wc_item == 'conflicted'
                        or snap.wc_props == 'conflicted'
                        or snap.wc_tree_conflicted
                        or bool(snap.conflict_aux_paths)
                        or p in persisted_ai
                    )
                    if was_conflicted:
                        by_rel[p] = ConflictResolutionItem(
                            relative_path=p,
                            conflict_kind='text',
                            can_ai_assist=False,
                            can_auto_resolve=False,
                            guidance='该文件冲突已清除（AI 已落账或人工已解决），点击「已处理，复核继续」完成收口。',
                        )
                dlg = ConflictResolutionDialog(
                    journal=journal,
                    batch_id=pb.batch_id,
                    conflicts=tuple(by_rel.values()),
                    tasks_dir=self._tasks_dir,
                    model_catalog_loader=model_loader,
                    model_resolver=model_resolver,
                    process_liveness_checker=self._liveness_checker,
                    parent=self,
                )
                dlg.exec()
                if dlg.result_action == 'resumed' and dlg.updated_journal is not None:
                    journal = dlg.updated_journal
                    paused = [b for b in journal.batches if b.status == 'paused_conflict']
                elif dlg.result_action == 'rollback':
                    self.refresh_inspection()
                    return
                else:
                    self.refresh_inspection()
                    return

            if parent_panel is not None and hasattr(parent_panel, '_run_merge_batches_async'):
                self.accept()
                parent_panel._run_merge_batches_async(
                    journal,
                    split_assessments=(),
                    wc_path=self._wc_path,
                )
                return

            # 独立实例化（无主面板）时同样在后台线程执行，避免阻塞弹窗事件循环
            self.btn_resume.setEnabled(False)
            self.btn_rollback.setEnabled(False)
            self.btn_takeover.setEnabled(False)
            self.btn_refresh.setEnabled(False)
            worker = _ReadOnlyTaskWorker(
                1,
                lambda ct: run_merge_task_batches(
                    journal,
                    split_assessments=(),
                    tasks_dir=self._tasks_dir,
                    cancel_token=ct,
                ),
                parent=None,
            )
            _ACTIVE_MERGE_WORKERS.add(worker)
            self_ref = weakref.ref(self)

            def _on_resume_ok(_done_id: int, outcome: object) -> None:
                dlg_r = self_ref()
                if dlg_r is None or not _is_alive(dlg_r):
                    return
                dlg_r.btn_refresh.setEnabled(True)
                dlg_r.refresh_inspection()
                if getattr(outcome, 'status', '') == 'completed':
                    show_warning(dlg_r, '合并已完成（未提交）', getattr(outcome, 'message', ''))
                elif getattr(outcome, 'status', '') == 'paused_conflict':
                    show_warning(dlg_r, '再次遇到冲突已暂停', getattr(outcome, 'message', '请重新点击继续合并处理当前冲突。'))
                else:
                    show_warning(dlg_r, '合并已暂停', getattr(outcome, 'message', ''))

            def _on_resume_err(_done_id: int, err_msg: str) -> None:
                dlg_r = self_ref()
                if dlg_r is None or not _is_alive(dlg_r):
                    return
                dlg_r.btn_refresh.setEnabled(True)
                dlg_r.refresh_inspection()
                show_error(dlg_r, '恢复续跑异常', redact_sensitive_text(err_msg))

            def _on_resume_done() -> None:
                _ACTIVE_MERGE_WORKERS.discard(worker)
                worker.deleteLater()

            worker.succeeded.connect(_on_resume_ok)
            worker.failed.connect(_on_resume_err)
            worker.finished.connect(_on_resume_done)
            worker.start()
            return


class ConflictResolutionDialog(QDialog):
    """Stage 3B 遇冲突暂停处置弹窗：人工解决续跑 / AI 辅助建议确认应用 / 中止精准回滚。"""

    def __init__(
        self,
        *,
        journal,
        batch_id: str,
        conflicts: tuple[ConflictResolutionItem, ...],
        tasks_dir: str | None = None,
        model_catalog_loader: Callable[[], dict] | None = None,
        model_resolver: Callable | None = None,
        process_liveness_checker=None,
        parent: QWidget | None = None,
    ):
        super().__init__(parent)
        self.setWindowTitle('合并冲突暂停处置（仅处理当前冲突项）')
        self.resize(920, 620)
        self._journal = journal
        self._batch_id = batch_id
        self._conflicts = conflicts
        self._tasks_dir = tasks_dir
        self._model_catalog_loader = model_catalog_loader
        self._model_resolver = model_resolver
        self._liveness_checker = process_liveness_checker
        self._proposals: dict[str, AiConflictProposal] = {}
        self._ai_resolved_sha: dict[str, str] = {}
        self._ai_resolved_props: dict[str, dict[str, str]] = {}
        self._manual_resolved: set[str] = set()
        self._ai_worker: _ReadOnlyTaskWorker | None = None
        self._ai_req_id: int = 0
        self.result_action: str = 'paused'  # 'resumed' | 'rollback' | 'paused'
        self.updated_journal = None

        # S3B-2：从已落盘日志预载本批已由 AI 即时确认落账的文件指纹，支持关闭弹窗后无缝重入
        cur_batch = next((b for b in journal.batches if b.batch_id == batch_id), None)
        if cur_batch is not None:
            for p_ai in cur_batch.ai_resolved_paths:
                snap_ai = cur_batch.post_batch_snapshots.get(p_ai)
                if snap_ai is not None:
                    self._ai_resolved_sha[p_ai] = snap_ai.content_sha256
                    self._ai_resolved_props[p_ai] = dict(snap_ai.props_sha256)

        root = QVBoxLayout(self)
        tip = QLabel(
            '当前批次已暂停在以下冲突项（优先保留目标测试分支原有业务逻辑）。'
            '纯文本冲突可生成 AI 建议并在人工核实后确认应用；属性（.prej）或目录树冲突请在 IDEA 中人工处理。',
            self,
        )
        tip.setWordWrap(True)
        root.addWidget(tip)

        self.conflict_tree = QTreeWidget(self)
        self.conflict_tree.setHeaderLabels(['路径', '冲突类型', '处置方式', '说明'])
        self.conflict_tree.setRootIsDecorated(False)
        self.conflict_tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for item in conflicts:
            status_lbl = 'AI 已确认应用（已落账）' if item.relative_path in self._ai_resolved_sha else '待处理'
            node = QTreeWidgetItem([item.relative_path, item.conflict_kind, status_lbl, item.guidance])
            node.setData(0, Qt.ItemDataRole.UserRole, item)
            self.conflict_tree.addTopLevelItem(node)
        self.conflict_tree.currentItemChanged.connect(self._on_conflict_selected)
        root.addWidget(self.conflict_tree, 1)

        self.diff_view = QPlainTextEdit(self)
        self.diff_view.setReadOnly(True)
        self.diff_view.setFont(mono_font())
        self.diff_view.setPlaceholderText('点击「AI 辅助生成合并建议」后，此处将展示差异对比；确认勾选后才会写入目标文件。')
        root.addWidget(self.diff_view, 2)

        ai_row = QHBoxLayout()
        self.btn_ai_suggest = QPushButton('AI 辅助生成合并建议', self)
        apply_button(self.btn_ai_suggest, 'secondary')
        self.btn_ai_suggest.clicked.connect(self._on_generate_ai_proposal)
        ai_row.addWidget(self.btn_ai_suggest)

        self.chk_confirm_ai = QCheckBox('我已核实合并建议保留目标分支原有业务逻辑', self)
        self.chk_confirm_ai.setEnabled(False)
        self.chk_confirm_ai.toggled.connect(self._refresh_ai_buttons)
        ai_row.addWidget(self.chk_confirm_ai, 1)

        self.btn_apply_ai = QPushButton('确认应用到当前文件', self)
        apply_button(self.btn_apply_ai, 'primary')
        self.btn_apply_ai.setEnabled(False)
        self.btn_apply_ai.clicked.connect(self._on_apply_ai_proposal)
        ai_row.addWidget(self.btn_apply_ai)
        root.addLayout(ai_row)

        btn_row = QHBoxLayout()
        self.btn_resume = QPushButton('已处理，复核继续', self)
        apply_button(self.btn_resume, 'primary')
        self.btn_resume.clicked.connect(self._on_resume_after_resolve)
        btn_row.addWidget(self.btn_resume)

        self.btn_rollback = QPushButton('中止并精准回滚', self)
        apply_button(self.btn_rollback, 'danger')
        self.btn_rollback.clicked.connect(self._on_abort_rollback)
        btn_row.addWidget(self.btn_rollback)

        btn_row.addStretch(1)
        btn_close = QPushButton('暂时关闭（保留现场）', self)
        btn_close.clicked.connect(self.reject)
        btn_row.addWidget(btn_close)
        root.addLayout(btn_row)

        if self.conflict_tree.topLevelItemCount() > 0:
            self.conflict_tree.setCurrentItem(self.conflict_tree.topLevelItem(0))

    def _current_conflict(self) -> ConflictResolutionItem | None:
        node = self.conflict_tree.currentItem()
        if node is None:
            return None
        return node.data(0, Qt.ItemDataRole.UserRole)

    def _on_conflict_selected(self) -> None:
        item = self._current_conflict()
        self.chk_confirm_ai.setChecked(False)
        if item is None:
            self.diff_view.clear()
            self.btn_ai_suggest.setEnabled(False)
            self.chk_confirm_ai.setEnabled(False)
            self.btn_apply_ai.setEnabled(False)
            return
        prop = self._proposals.get(item.relative_path)
        self.diff_view.setPlainText(prop.unified_diff if prop is not None else item.guidance)
        already_ai = item.relative_path in self._ai_resolved_sha
        self.btn_ai_suggest.setEnabled(item.can_ai_assist and not already_ai)
        self.chk_confirm_ai.setEnabled(prop is not None and not already_ai)
        self._refresh_ai_buttons()

    def _refresh_ai_buttons(self) -> None:
        item = self._current_conflict()
        has_prop = item is not None and item.relative_path in self._proposals
        already_ai = item is not None and item.relative_path in self._ai_resolved_sha
        self.btn_apply_ai.setEnabled(bool(has_prop and not already_ai and self.chk_confirm_ai.isChecked()))

    def _on_generate_ai_proposal(self) -> None:
        item = self._current_conflict()
        if item is None or not item.can_ai_assist or self._ai_worker is not None:
            return
        target_rel = item.relative_path
        wc_root = self._journal.target_wc_path
        model_loader = self._model_catalog_loader
        model_resolver = self._model_resolver
        self._ai_req_id += 1
        req_id = self._ai_req_id
        self.btn_ai_suggest.setEnabled(False)
        self.btn_apply_ai.setEnabled(False)
        self.chk_confirm_ai.setEnabled(False)
        self.btn_resume.setEnabled(False)
        self.btn_rollback.setEnabled(False)
        self.diff_view.setPlainText(f'正在通过严格内网/本机通道为 `{target_rel}` 生成合并建议（不阻塞界面）…')

        def _work(cancel_token: SvnCancelToken):
            return generate_ai_conflict_proposal(
                wc_root,
                target_rel,
                catalog_loader=model_loader,
                model_resolver=model_resolver,
                cancel_token=cancel_token,
            )

        worker = _ReadOnlyTaskWorker(req_id, _work, parent=None)
        self._ai_worker = worker
        _ACTIVE_MERGE_WORKERS.add(worker)
        self_ref = weakref.ref(self)

        def _restore_btns() -> None:
            dlg = self_ref()
            if dlg is None or not _is_alive(dlg):
                return
            dlg.btn_resume.setEnabled(True)
            dlg.btn_rollback.setEnabled(True)
            cur = dlg._current_conflict()
            if cur is not None:
                already_ai = cur.relative_path in dlg._ai_resolved_sha
                dlg.btn_ai_suggest.setEnabled(cur.can_ai_assist and not already_ai)
                dlg.chk_confirm_ai.setEnabled(cur.relative_path in dlg._proposals and not already_ai)
                dlg._refresh_ai_buttons()

        def _ok(done_id: int, prop_obj: object) -> None:
            dlg = self_ref()
            if dlg is None or not _is_alive(dlg) or done_id != dlg._ai_req_id:
                return
            prop = prop_obj
            dlg._proposals[target_rel] = prop  # type: ignore[assignment]
            cur = dlg._current_conflict()
            if cur is not None and cur.relative_path == target_rel:
                dlg.diff_view.setPlainText(
                    f'# 模型：{prop.model_name} | 摘要：{prop.summary}\n\n{prop.unified_diff}'  # type: ignore[attr-defined]
                )
                dlg.chk_confirm_ai.setChecked(False)
            _restore_btns()

        def _err(done_id: int, err_msg: str) -> None:
            dlg = self_ref()
            if dlg is None or not _is_alive(dlg) or done_id != dlg._ai_req_id:
                return
            dlg.diff_view.setPlainText(f'未能生成 AI 建议，请转人工处理：{redact_sensitive_text(err_msg)}')
            show_warning(dlg, '无法生成 AI 建议（转人工处理）', redact_sensitive_text(err_msg))
            _restore_btns()

        def _cleanup() -> None:
            _ACTIVE_MERGE_WORKERS.discard(worker)
            dlg = self_ref()
            if dlg is not None and _is_alive(dlg) and dlg._ai_worker is worker:
                dlg._ai_worker = None
            worker.deleteLater()

        worker.succeeded.connect(_ok)
        worker.failed.connect(_err)
        worker.finished.connect(_cleanup)
        worker.start()

    def _on_apply_ai_proposal(self) -> None:
        item = self._current_conflict()
        if item is None:
            return
        prop = self._proposals.get(item.relative_path)
        if prop is None or not self.chk_confirm_ai.isChecked():
            return
        try:
            post_sha, post_props, updated_journal = apply_ai_conflict_proposal(
                self._journal,
                proposal=prop,
                user_confirmed=True,
                batch_id=self._batch_id,
                tasks_dir=self._tasks_dir,
            )
        except Exception as exc:
            show_warning(self, '应用 AI 建议失败', redact_sensitive_text(str(exc)))
            return
        self._journal = updated_journal
        self._ai_resolved_sha[item.relative_path] = post_sha
        self._ai_resolved_props[item.relative_path] = post_props
        node = self.conflict_tree.currentItem()
        if node is not None:
            node.setText(2, 'AI 已确认应用（已落账）')
        self.chk_confirm_ai.setEnabled(False)
        self.btn_ai_suggest.setEnabled(False)
        self.btn_apply_ai.setEnabled(False)

    def _on_resume_after_resolve(self) -> None:
        manual_paths = tuple(
            sorted(c.relative_path for c in self._conflicts if c.relative_path not in self._ai_resolved_sha)
        )
        ai_paths = tuple(sorted(self._ai_resolved_sha.keys()))
        try:
            updated = finalize_batch_after_conflicts(
                self._journal,
                batch_id=self._batch_id,
                manual_resolved_paths=manual_paths,
                ai_resolved_paths=ai_paths,
                ai_expected_post_sha256=dict(self._ai_resolved_sha),
                ai_expected_post_props_sha256=dict(self._ai_resolved_props),
                tasks_dir=self._tasks_dir,
            )
        except Exception as exc:
            show_warning(self, '尚不能继续后续批次', redact_sensitive_text(str(exc)))
            return
        self.updated_journal = updated
        self.result_action = 'resumed'
        self.accept()

    def _on_abort_rollback(self) -> None:
        self._cancel_ai_worker()
        self.result_action = 'rollback'
        self.reject()

    def _cancel_ai_worker(self) -> None:
        self._ai_req_id += 1
        worker = self._ai_worker
        if worker is not None:
            worker.cancel()
            if worker.isRunning():
                worker.wait(1500)
            self._ai_worker = None

    def reject(self) -> None:
        self._cancel_ai_worker()
        super().reject()

    def closeEvent(self, event) -> None:
        self._cancel_ai_worker()
        super().closeEvent(event)
